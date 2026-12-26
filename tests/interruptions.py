"""What a script leaves behind when it stops part-way, against a fake machine in temporary folders.

An audit hook sees each file that the script, or a command of the fake, creates, replaces, removes or
changes, before it happens. From that, Interruptions gives the two ways to stop at every one of those
moments: the power goes (`cuts`), and nothing after it runs, or that one step fails (`failures`), and the
script's own handling does run.
"""

import contextlib
import copy
import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from typing import NamedTuple
from unittest import mock

CHANGES = ('os.rename', 'os.remove', 'os.mkdir', 'os.rmdir', 'os.chmod', 'os.symlink')
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
# A larger file is a sparse one, kept as its size.
SPARSE = 1024 * 1024
_active = None


def _audit(event, arguments):
    if _active is None or (event != 'open' and event not in CHANGES):
        return
    if event == 'open' and not (isinstance(arguments[2], int) and arguments[2] & WRITING):
        return
    paths = [os.path.abspath(os.fspath(p)) for p in arguments[:2] if isinstance(p, (str, os.PathLike))]
    if paths:
        _active.changing(event, paths)


sys.addaudithook(_audit)


class HalfwayError(Exception):
    """A fake's command stops here; the script sees that command fail."""


class Cut(NamedTuple):
    """What is left after the power went at one moment: the files, and the fake's own state."""

    step: str
    files: dict
    machine: dict


def entry(path):
    """What a path holds, or None when nothing is there."""
    if not os.path.lexists(path):
        return None
    info = os.lstat(path)
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return 'link', mode, os.readlink(path)
    if stat.S_ISDIR(info.st_mode):
        return 'folder', mode, None
    if info.st_size > SPARSE:
        return 'sparse', mode, info.st_size
    return 'file', mode, Path(path).read_bytes()


class Interruptions:
    """The runner of a script under test: it passes each command to `machine` and watches `folders`.
    `error` makes the exception the script's own runner raises for a failed command. What the commands named
    in `whole`, by how they begin, do to the folders only stands for a mount or a device, so it is never cut in half."""

    def __init__(self, machine, *folders, error=RuntimeError, whole=()):
        self.machine, self.folders, self.error, self.whole = machine, [str(f) for f in folders], error, whole
        self.command = self.found = self.at = None
        self.lasting = False
        self.start = self.files(), self.state()

    def __call__(self, *command):
        self.command = command
        try:
            self.step('starts')
            output = self.machine(*command)
            self.step('ends')
            return output
        except HalfwayError:
            raise self.error(command) from None
        finally:
            self.command = None

    # What is there, and putting it back.

    def files(self):
        found = {}
        for folder in self.folders:
            for path, folders, files in os.walk(folder):
                for name in (path, *(os.path.join(path, name) for name in (*folders, *files))):
                    found[name] = entry(name)
        return found

    def state(self):
        return copy.deepcopy({key: value for key, value in vars(self.machine).items() if key != 'calls'})

    def restore(self, files, machine):
        for folder in self.folders:
            shutil.rmtree(folder, ignore_errors=True)
        for path, (kind, mode, content) in sorted(files.items()):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            if kind == 'folder':
                Path(path).mkdir(exist_ok=True)
            elif kind == 'link':
                os.symlink(content, path)
                continue
            else:
                with open(path, 'wb') as handle:
                    handle.write(content) if kind == 'file' else handle.truncate(content)
            os.chmod(path, mode)
        vars(self.machine).update(copy.deepcopy(machine), calls=[])

    def reset(self):
        self.restore(*self.start)

    # Watching a run.

    @contextlib.contextmanager
    def watching(self):
        global _active
        # What a power cut can still undo: files not yet flushed, and renames and removals whose folder is not.
        self.unflushed, self.undone, self.count, self.failed = set(), {}, 0, None
        self.flushed = {}  # what each file held when it was flushed: Python may write the rest later
        flush = os.fsync

        def fsync(descriptor):
            path = os.readlink(f'/proc/self/fd/{descriptor}')
            flush(descriptor)
            self.unflushed.discard(path)
            self.flushed[path] = entry(path)[2]
            for name in [name for name in self.undone if os.path.dirname(name) == path]:
                del self.undone[name]

        with mock.patch('os.fsync', fsync):
            _active = self
            try:
                yield
            finally:
                _active = None

    def changing(self, event, paths):
        global _active
        if not any(paths[0].startswith(folder + '/') for folder in self.folders) or '/run/' in paths[0] + '/':
            return
        if self.command and ' '.join(self.command).startswith(self.whole):
            return
        _active = None  # what follows reads the folders
        try:
            truncated = paths[0] if event == 'open' else None
            self.step(f'{event} {paths[0].removeprefix(self.folders[0])}', truncated)
            if self.command and self.command[0] != 'sbctl':
                return  # Limine's tools flush what they write; sbctl does not
            if event == 'open':
                self.unflushed.add(paths[0])
            elif event == 'os.remove':
                self.undone.setdefault(paths[0], entry(paths[0]))
            elif event == 'os.rename':
                self.undone.setdefault(paths[1], entry(paths[1]))
                if paths[0] in self.unflushed or entry(paths[0])[2] != self.flushed.get(paths[0], entry(paths[0])[2]):
                    self.unflushed.discard(paths[0])
                    self.unflushed.add(paths[1])
        finally:
            _active = self

    def step(self, what, truncated=None):
        label = f'{" ".join(self.command)}: {what}' if self.command else what
        self.count += 1
        if self.found is not None:
            files, machine = self.files(), self.state()
            self.keep(label, files, machine)
            if truncated:
                self.keep(f'{label}, still empty', {**files, truncated: ('file', 0o600, b'')}, machine)
            # The disk keeps what is not flushed yet in any order: without all of it, or without one of it.
            pending = {**{name: ('file', 0o600, b'') for name in self.unflushed if name in files}, **self.undone}
            for some in [pending, *({name: held} for name, held in pending.items() if len(pending) > 1)]:
                if some:
                    lost = {name: held for name, held in (files | some).items() if held}
                    self.keep(
                        f'{label}, before the disk has {", ".join(sorted(map(os.path.basename, some)))}', lost, machine
                    )
        elif self.count == self.at or (self.lasting and self.failed and not self.command):
            self.failed = self.failed or label
            if self.command:
                raise HalfwayError
            raise OSError(errno.ENOSPC, f'injected at: {what}')

    def keep(self, step, files, machine):
        if not self.found or (self.found[-1].files, self.found[-1].machine) != (files, machine):
            self.found.append(Cut(step, files, machine))

    # The two ways to stop.

    def cuts(self, action):
        """What a power cut leaves at each step of `action`, its end included."""
        self.found = []
        try:
            with self.watching():
                action()
                self.step('the end')
            return self.found
        finally:
            self.found = None

    def failures(self, action, lasting=False):
        """Run `action` once for each of its steps, each time with that step failing; yield its name and the
        error the action ended with, or None when it went on without that step. With `lasting`, every later
        write of the script fails too, as on a full disk."""
        self.lasting = lasting
        for at in range(1, sys.maxsize):
            self.reset()
            self.at = at
            try:
                with self.watching():
                    action()
                error = None
            except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as raised:
                error = raised
            finally:
                self.at = None
            if self.failed is None:
                return
            yield self.failed, error
