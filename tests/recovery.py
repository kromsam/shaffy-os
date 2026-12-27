"""A machine in temporary folders on which `./bin/shaffy` runs for real and can stop at every write.

`/` and `/home` are two folders. The commands, both applies, root's steps, the records, the journals and the
ledger are the repository's own code, run through its command line. Only what reaches outside them has a
stand-in: chezmoi, the render, Ansible's roles, snapper, the settings' schema and the system's prerequisites.

Each command runs in a process of its own, which `stop` ends just before its Nth change to a file, as a power
cut would: nothing after it runs, no `finally` either. A journal line stops halfway. `by` makes that change fail
instead, as Ctrl-C or a full disk would.
"""

import contextlib
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import sys
import traceback
from types import SimpleNamespace
from typing import NamedTuple
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT
from shaffy import apply, cli, integrations, ledger, root_op, sharing, system  # noqa: F401 — loaded once, for every child

CHANGES = ('os.rename', 'os.remove', 'os.mkdir', 'os.rmdir', 'os.symlink')
WRITING = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
STOPPED = 137
USERS = {'ada': 4201, 'bob': 4202}
SERVICE = {
    'kind': 'wants-link',
    'unit': 'demo.service',
    'link': '~/.config/systemd/user/default.target.wants/demo.service',
}
AUTOSTART = {'kind': 'autostart', 'path': '~/.config/autostart/demo.desktop'}


class Outcome(NamedTuple):
    """How a command ended: its exit status, or None when it was stopped, and what it printed."""

    code: int | None
    output: str
    changes: int


class Machine:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.root, self.homes, self.kept = (self.folder / name for name in ('root', 'home', 'snapshots'))
        self.managers = self.folder / 'managers'  # what each user's running systemd has loaded and started
        for path in (self.root / 'etc', self.homes, self.kept, self.managers):
            path.mkdir(parents=True)
        self.checkout = {'sha256': 'first', 'head': None, 'dirty': False}
        for user in USERS:
            self.write_supplement(self.homes / user / 'supplement', user, value='one')

    # -- the person's side ---------------------------------------------------
    def write_supplement(self, folder, user, **settings):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'config.yaml').write_text(json.dumps({'supplement_id': f'{user}-desktop', **settings}))

    def supplement(self, user):
        """Where the person keeps the supplement now."""
        (config,) = (self.homes / user).glob('supplement*/config.yaml')
        return config.parent

    def settings(self, user):
        return json.loads((self.supplement(user) / 'config.yaml').read_text())

    def set(self, user, **settings):
        path = self.supplement(user) / 'config.yaml'
        path.write_text(json.dumps({**self.settings(user), **settings}))

    def move_supplement(self, user):
        now = self.supplement(user)
        now.rename(now.with_name('supplement' if now.name != 'supplement' else 'supplement-moved'))

    def snapshots(self, config):
        return sorted(self.kept.glob(f'*-{config}'))

    def keep(self, config):
        """What snapper, or a package transaction, keeps of `/` or `/home` at this moment."""
        shutil.copytree(
            {'root': self.root, 'home': self.homes}[config],
            self.kept / f'{len(list(self.kept.iterdir())):03d}-{config}',
            symlinks=True,
        )

    def save(self):
        """The whole machine as it is; `restore` puts it back."""
        held = self.folder / f'held-{len(list(self.folder.glob("held-*")))}'
        for path in (self.root, self.homes, self.kept, self.managers):
            shutil.copytree(path, held / path.name, symlinks=True)
        return held

    def restore(self, held):
        for path in (self.root, self.homes, self.kept, self.managers):
            shutil.rmtree(path)
            shutil.copytree(held / path.name, path, symlinks=True)

    def roll_back(self, snapshot):
        target = {'root': self.root, 'home': self.homes}[snapshot.name.partition('-')[2]]
        shutil.rmtree(target)
        shutil.copytree(snapshot, target, symlinks=True)
        for user in USERS:  # the restart that follows loads the unit files as they are now
            self.load_units(user)

    # -- the user manager ----------------------------------------------------
    def units(self, user):
        folder = self.homes / user / '.config/systemd/user'
        return sorted([str(p.relative_to(folder)), os.readlink(p)] for p in folder.rglob('*') if p.is_symlink())

    def manager(self, user):
        path = self.managers / user
        return json.loads(path.read_text()) if path.exists() else {'loaded': [], 'started': []}

    def load_units(self, user, started=()):
        (self.managers / user).write_text(json.dumps({'loaded': self.units(user), 'started': list(started)}))

    # -- the records ---------------------------------------------------------
    def state(self, user):
        return self.homes / user / '.local/state/shaffy'

    def record(self, user):
        return self.whole(self.state(user) / 'binding.json')

    def root_record(self, user):
        return self.whole(self.root / f'shaffy/targets/{USERS[user]}.json')

    @staticmethod
    def whole(path):
        """The record at PATH; None without one, or when a test damaged it."""
        try:
            return json.loads(path.read_text())
        except FileNotFoundError, ValueError:
            return None

    def ledger(self, user):
        path = self.state(user) / 'ledger.json'
        return json.loads(path.read_text())['integrations'] if path.exists() else {}

    def pending(self, user):
        """The unfinished operation as (the user record's, the root record's)."""
        return tuple(
            record and record['pending'] and record['pending']['op']
            for record in (self.record(user), self.root_record(user))
        )

    def events(self, user, root=False):
        journal = (
            self.root / f'shaffy/targets/{USERS[user]}.journal.jsonl' if root else self.state(user) / 'journal.jsonl'
        )
        found = []
        for line in journal.read_text().splitlines() if journal.exists() else []:
            with contextlib.suppress(ValueError):  # a line the power cut in half
                found.append(json.loads(line))
        return found

    def situation(self, user):
        """Everything a person's next command is decided by."""
        found = [self.supplement(user).name, self.settings(user), self.checkout]
        for path in (
            self.state(user) / 'binding.json',
            self.state(user) / 'ledger.json',
            *sorted((self.root / 'shaffy/targets').glob('*.json')),
        ):
            found.append(path.read_text() if path.exists() else None)
        return hashlib.sha256(json.dumps(found).encode()).hexdigest()

    def left(self):
        """A digest of both folders, for telling two stops apart: operation names and times left out."""
        found = []
        for path in sorted((*self.root.rglob('*'), *self.homes.rglob('*'))):
            kind = os.readlink(path) if path.is_symlink() else path.read_text() if path.is_file() else None
            found.append(re.sub(r'\d{8}T\d{6}Z-\w{6}|\d{4}-\d\d-\d\dT[\d:+]+|\.tmp\w+|-\w{8}\b', '', f'{path} {kind}'))
        return hashlib.sha256('\n'.join(sorted(found)).encode()).hexdigest()

    # -- running a command ---------------------------------------------------
    def run(self, user, *arguments, stop=None, by='cut', fail=None):
        """Run `./bin/shaffy ARGUMENTS` as USER. STOP ends it just before that change to a file; BY 'interrupt' is
        Ctrl-C there, and BY 'full' has the disk full from there on, for this command. FAIL
        makes one stand-in fail: 'pre', 'post', 'chezmoi', 'dotfiles', 'busy', 'validate' or 'role'."""
        report = self.folder / 'report'
        report.unlink(missing_ok=True)
        child = os.fork()
        if not child:
            code, text, counter = 1, io.StringIO(), _Counter(self, stop, by, report)
            try:
                with contextlib.redirect_stdout(text), contextlib.redirect_stderr(text):
                    self._stand_in(user, fail)
                    counter.start()
                    try:
                        code = cli.main(list(arguments))
                    except SystemExit as error:
                        code = error.code
                    except BaseException:
                        traceback.print_exc()
                    counter.active = False
                counter.finish(code, text.getvalue())
            finally:
                os._exit(1)
        _, status = os.waitpid(child, 0)
        if os.waitstatus_to_exitcode(status) == STOPPED:
            return Outcome(None, '', stop)
        return Outcome(*json.loads(report.read_text()))

    def _stand_in(self, user, fail):
        """Replace, in the child, what reaches outside the two folders."""
        home, uid = self.homes / user, USERS[user]
        os.environ.clear()
        os.environ.update(
            HOME=str(home),
            PATH='/nonexistent',
            SHAFFY_TEST_PREREQUISITES='fake',
            SHAFFY_TEST_ROOT_STATE=str(self.root / 'shaffy'),
        )
        # A folder of its own, outside both, so that a temporary file is no change to the machine.
        account = SimpleNamespace(pw_uid=uid, pw_name=user, pw_dir='/nonexistent')
        key = self.folder / 'desktop-key'
        key.write_text('built\n')

        def load(checkout, supplement=None, without=False, **_):
            from shaffy.selection import resolve

            selection = resolve(supplement, without)
            own = json.loads((Path(selection['path']) / 'config.yaml').read_text()) if selection['path'] else {}
            integration = {
                'state': own.get('integration'),
                'scope': 'home',
                'targets': [],
                'activation': [SERVICE, AUTOSTART][: own.get('activation', 2)],
            }
            return {
                'shaffy': {
                    'settings': {'value': own.get('value')},
                    'selection': {**selection, 'supplement_id': own.get('supplement_id')},
                    'integrations': {'demo': integration},
                    'assets': {},
                    'dotfiles': None,
                    'reference_paths': [],
                }
            }

        def snapshot(config, original):
            def take(adapter, *arguments, **options):
                named = config or arguments[0]
                if fail in arguments:
                    raise sys.modules[original.__module__].__dict__['RootError' if config is None else 'ApplyError'](
                        f'snapper could not create the {fail} snapshot: no space left on device'
                    )
                number = original(adapter, *arguments, **options)
                self.keep(named)
                return number

            return take

        def chezmoi(name):
            return _Chezmoi(name, home, self.state(user), load, fail)

        def start_units(wrapper, units, _original=apply.HomeApply._start_units):
            if units or wrapper.units_changed:
                self.load_units(user, units)
            _original(wrapper, units)

        catalogue = {'demo': {'scope': 'home', 'activation': [SERVICE, AUTOSTART]}}
        for target, value in {
            'os.fsync': lambda descriptor: None,
            'os.getuid': lambda: uid,
            'pwd.getpwuid': lambda number: account if number == uid else pwd_entry(number),
            'shaffy.root_op._in_container': lambda: True,
            'shaffy.system._in_container': lambda: True,
            'shaffy.loader.load': load,
            'shaffy.apply.load': load,
            'shaffy.system.load': load,
            'shaffy.integrations.load_catalogue': lambda *_: (catalogue, []),
            'shaffy.apply.source_manifest': lambda checkout: self.checkout,
            'shaffy.system.source_manifest': lambda checkout: self.checkout,
            'shaffy.source.release': lambda checkout: None,
            'shaffy.apply.prepare': lambda *_: (chezmoi('dotfiles'), []),
            'shaffy.apply.render': lambda *_, **__: {'problems': []},
            'shaffy.apply.signing_note': lambda *_: None,
            'shaffy.apply.validate_applied': lambda home: ['niri: a broken line'] if fail == 'validate' else [],
            'shaffy.desktop_key.problems': list,
            'shaffy.desktop_key.build': lambda checkout: key,
            'shaffy.apply.HomeApply._shaffy_pass': lambda *_: chezmoi('shaffy'),
            'shaffy.apply.HomeApply._start_units': start_units,
            'shaffy.bootstrap.problems': lambda *_, **__: [],
            'shaffy.system.SystemApply._run_play': lambda wrapper, *play: self._play(user, fail, *play),
            'shaffy.cli._profiles_status': list,
            'shaffy.cli._named_dotfiles': lambda strict=False: None,
            'shaffy.apply.FakeSnapper.snapshot': snapshot('home', apply.FakeSnapper.snapshot),
            'shaffy.root_op.FakeSnapper.snapshot': snapshot(None, root_op.FakeSnapper.snapshot),
        }.items():
            mock.patch(target, value).start()

    def _play(self, *arguments, **options):
        """Ansible ends by itself on Ctrl-C and on a task that fails."""
        try:
            return self._tasks(*arguments, **options)
        except KeyboardInterrupt:
            return 99
        except OSError as error:
            print(f'the role failed: {error}')
            return 2

    def _tasks(self, user, fail, playbook, operation, tags=None):
        """What Ansible does with site.yml and records.yml: root's own steps, and between them a role that
        writes two files and has a package transaction take a snapshot of `/`."""
        state = self.root / 'shaffy'
        (state / 'ops' / operation['op']).mkdir(parents=True, exist_ok=True)
        common = ['--op', operation['op'], '--uid', str(operation['target']['uid'])]
        common += ['--test-prerequisites', 'fake', '--state-dir', str(state)]
        if playbook == 'records.yml':
            binding = operation.get('binding') or {}
            named = {'--mode': 'mode', '--path': 'path', '--supplement-id': 'supplement_id'}
            moved = [part for option, name in named.items() if binding.get(name) for part in (option, binding[name])]
            return root_op.main([operation['action'], *common, *moved])
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            code = root_op.main(
                [
                    *('begin', *common, '--user', user, '--home', operation['target']['home']),
                    *('--capture', operation['capture'], '--manifest-sha256', operation['manifest_sha256']),
                ]
            )
        if code:
            return code
        settings = json.loads(Path(json.loads(printed.getvalue())['settings_file']).read_text())
        for name in ('first', 'second'):
            self.keep('root')
            if fail == 'role' and name == 'second':
                print('the role failed')
                return 2
            (self.root / f'etc/{user}-{name}').write_text(str(settings['shaffy']['settings']['value']))
        return root_op.main(['finish', *common])

    # -- what must hold ------------------------------------------------------
    def files(self, user):
        """The home and the system as this user's applies write them, Shaffy OS's own state aside."""
        home = self.homes / user
        found = [p for p in home.rglob('*') if '.local/state' not in str(p) and not p.is_dir() | p.is_symlink()]
        found += [p for p in home.rglob('*') if p.is_symlink()]
        found += (self.root / 'etc').glob(f'{user}-*')
        return {str(p.relative_to(self.folder)): os.readlink(p) if p.is_symlink() else p.read_text() for p in found}

    def copies(self):
        """What a person could need afterwards: each operation's copies and captures, and the snapshots."""
        folders = [*self.homes.glob('*/.local/state/shaffy/runs/*/*'), *(self.root / 'shaffy/ops').glob('*/capture')]
        return {str(path) for path in (*folders, *self.kept.iterdir())}

    def do(self, user, *arguments, **options):
        """Run a command and check what must hold after every one, whatever stopped it."""
        files, copies = {name: self.files(name) for name in USERS}, self.copies()
        last = {root: (r or {}).get('last_completed_op') for root, r in self.records(user).items()}
        outcome = self.run(user, *arguments, **options)
        told = f'$ shaffy {" ".join(arguments)} {options}  -> {outcome.code}\n{outcome.output}'
        held = [name for name in USERS if (self.root_record(name) or {}).get('pending')]
        assert len(held) < 2, f'root holds an operation of {held} at once\n{told}'
        assert 'Traceback' not in outcome.output, told
        now = {name: self.files(name) for name in USERS}
        assert all(now[name] == files[name] for name in USERS if name != user), f"another user's files changed\n{told}"
        if '--abandon' in arguments:
            assert now == files, f'abandon changed a file\n{told}'
            assert copies <= self.copies(), f'abandon deleted {copies - self.copies()}\n{told}'
        if 'nothing was changed' in outcome.output or 'changed nothing' in outcome.output:
            assert now == files, f'it says that nothing was changed\n{told}'
        for root, record in self.records(user).items():
            op = (record or {}).get('last_completed_op')
            if op and op != last[root]:
                self.complete(user, op, root, told)
        return outcome

    def records(self, user):
        return {False: self.record(user), True: self.root_record(user)}

    def complete(self, user, op, root, told):
        """An operation that has just been recorded as complete did all of its work."""
        capture = self.root / f'shaffy/ops/{op}/capture' if root else self.state(user) / f'runs/{op}/capture'
        settings = json.loads((capture / 'supplement/config.yaml').read_text())
        of_system = root or any(e['op'] == op and e.get('scope') == 'system' for e in self.events(user))
        parts = (
            [f'etc/{user}-first', f'etc/{user}-second']
            if of_system
            else [f'{user}/.config/{name}' for name in ('shaffy-one', 'shaffy-two', 'dotfiles-one', 'dotfiles-two')]
        )
        for part in parts:
            path = (self.root if of_system else self.homes) / part
            assert path.exists() and path.read_text() == settings['value'], f'{op} is complete without {part}\n{told}'
        if not of_system:
            loaded = self.manager(user)['loaded']
            assert loaded == self.units(user), f'{op} is complete, systemd still has the units {loaded}\n{told}'
            entry = self.ledger(user).get('demo') or {'state': None}
            assert not entry.get('transition'), f'{op} is complete, the ledger is not\n{told}'
            if settings.get('integration') in ('managed', 'disabled') and entry['state']:
                assert entry['state'] == settings['integration'], f'{op} is complete, the ledger is not\n{told}'


def pwd_entry(number, _original=pwd.getpwuid):
    for user, uid in USERS.items():
        if uid == number:
            return SimpleNamespace(pw_uid=uid, pw_name=user, pw_dir='/nonexistent')
    return _original(number)


class _Counter:
    """Counts the changes the child makes to the machine and ends it just before number `stop`."""

    def __init__(self, machine, stop, by, report):
        self.folders = [f'{machine.root}/', f'{machine.homes}/']
        self.stop, self.by, self.report, self.count, self.active = stop, by, report, 0, False

    def start(self):
        write = os.write

        def halfway(descriptor, data):
            if self.active and self.ours(os.readlink(f'/proc/self/fd/{descriptor}')):
                self.step(lambda: write(descriptor, data[: len(data) // 2]))
            return write(descriptor, data)

        os.write = halfway
        self.active = True
        sys.addaudithook(self.audit)

    def ours(self, path):
        return any(path.startswith(folder) for folder in self.folders)

    def audit(self, event, arguments):
        if not self.active or (event != 'open' and event not in CHANGES):
            return
        if event == 'open' and not (isinstance(arguments[2], int) and arguments[2] & WRITING):
            return
        path = arguments[0]
        if isinstance(path, (str, os.PathLike)):
            # shutil.rmtree names what it removes relative to an open folder.
            relative = event in ('os.remove', 'os.rmdir') and arguments[-1] != -1
            if relative or self.ours(os.path.abspath(path)):
                self.step(takes_space=event in ('open', 'os.mkdir', 'os.symlink'))

    def step(self, partly=None, takes_space=True):
        self.count += 1
        if self.by == 'full':
            if self.stop and self.count >= self.stop and takes_space:
                if partly and self.count == self.stop:
                    partly()
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        elif self.count == self.stop and self.by == 'interrupt':
            raise KeyboardInterrupt
        elif self.count == self.stop:
            self.active = False
            if partly:
                partly()
            os._exit(STOPPED)

    def finish(self, code, output):
        self.report.write_text(json.dumps([code, output, self.count]))
        os._exit(0)


class _Chezmoi:
    """One pass: two files that hold the settings' value and, in the first pass, the integration's activation."""

    def __init__(self, name, home, state, load, fail):
        self.name, self.home, self.state, self.load, self.fail = name, home, state, load, fail

    def targets(self):
        pending = json.loads((self.state / 'binding.json').read_text())['pending']
        captured = Path(pending['capture']) / 'supplement'
        shaffy = self.load(ROOT, supplement=captured)['shaffy']
        value = shaffy['settings']['value']
        wanted = {f'.config/{self.name}-{part}': value for part in ('one', 'two')}
        integration = shaffy['integrations']['demo']
        if self.name == 'shaffy' and integration['state'] == 'managed':
            for record in integration['activation']:
                wanted[(record.get('link') or record['path'])[2:]] = ('link', '/usr/lib/demo')
        return wanted

    def differing(self):
        for relative, wanted in self.targets().items():
            path = self.home / relative
            found = ('link', os.readlink(path)) if path.is_symlink() else path.read_text() if path.exists() else None
            if found != wanted:
                yield relative, wanted

    def run(self, *arguments):
        try:
            return self.answer(*arguments)
        except OSError as error:
            return self.done(code=1, error=f'chezmoi: {error}')

    def answer(self, command, *_):
        if command == 'status':
            return self.done(''.join(f' M {relative}\n' for relative, _ in self.differing()))
        if command == 'managed':
            return self.done('.config\n')
        if command == 'verify':
            return self.done(code=int(any(self.differing())))
        if self.fail == 'busy' and self.name == 'shaffy':
            return self.done(code=1, error='chezmoi: timeout obtaining persistent state lock')
        for number, (relative, wanted) in enumerate(list(self.differing())):
            if number and self.fail == {'shaffy': 'chezmoi', 'dotfiles': 'dotfiles'}[self.name]:
                return self.done(code=1, error='chezmoi: no space left on device')
            path = self.home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.unlink(missing_ok=True)
            if isinstance(wanted, tuple):
                path.symlink_to(wanted[1])
            else:
                path.write_text(wanted)
        return self.done()

    @staticmethod
    def done(output='', code=0, error=''):
        return SimpleNamespace(returncode=code, stdout=output, stderr=error)


# -- following the tool ------------------------------------------------------
NAMED = (
    # What a message names, and the command a person then types.
    (r'apply --system --abandon', ('apply', '--system', '--abandon')),
    (
        r'--adopt-system-record --new-id',
        ('supplement', 'attach', '--supplement', '{supplement}', '--adopt-system-record', '--new-id'),
    ),
    (r'--adopt-system-record', ('supplement', 'attach', '--supplement', '{supplement}', '--adopt-system-record')),
    (r'supplement rebind.*--new-id', ('supplement', 'rebind', '--path', '{supplement}', '--new-id')),
    (r'supplement rebind', ('supplement', 'rebind', '--path', '{supplement}')),
    (r'supplement attach', ('supplement', 'attach', '--supplement', '{supplement}')),
    (r'integration demo.* adopt', ('integration', 'demo', 'adopt')),
    (r'integration demo.*release', ('integration', 'demo', 'release')),
    (r'--resume', ('apply', '--resume')),
    (r'(?<!--system )--abandon', ('apply', '--abandon')),
    (r'apply --system(?! --abandon)', ('apply', '--system')),
)


def named(output):
    """The commands a message names, in the order a person would try them."""
    text = re.sub(r'\s+', ' ', output)
    return [command for pattern, command in NAMED if re.search(pattern, text)]


class NoWayOutError(AssertionError):
    pass


def way_out(machine, user, limit=25):
    """Follow what the tool names from here until both applies succeed; the commands it took.

    A person reads the last refusal first and `status` next, and tries no command twice in one situation.
    """
    tried, steps = {}, []

    def do(*command):
        try:
            found = machine.do(user, *command)
        except AssertionError as error:
            raise NoWayOutError(f'{error}{told(steps)}') from error
        steps.append((command, found.code, found.output.strip()))
        return found

    while len(steps) < limit:
        for goal in (('apply',), ('apply', '--system')):
            outcome = do(*goal)
            if outcome.code:
                break
        else:
            outcome = do('apply')  # the system apply left the home as it was
            if outcome.code == 0:
                return [command for command, _, _ in steps]
        while outcome.code:
            done = tried.setdefault(machine.situation(user), set())
            other = re.search(r'of another user, (\w+),', outcome.output)
            if other and other.group(1) not in done:
                done.add(other.group(1))
                way_out(machine, other.group(1))
                outcome = do('apply', '--resume')
                continue
            choices = named(outcome.output) + named(do('status', '--no-drift').output)
            choice = next((c for c in choices if c not in done), None)
            if not choice:
                raise NoWayOutError(f'nothing left to try{told(steps)}')
            done.add(choice)
            outcome = do(*(part.format(supplement=machine.supplement(user)) for part in choice))
            if len(steps) > limit:
                break
    raise NoWayOutError(f'still not through after {limit} commands{told(steps)}')


def told(steps):
    return ''.join(f'\n$ shaffy {" ".join(command)}  -> {code}\n    {output}' for command, code, output in steps)
