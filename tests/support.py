"""Shared guards separating fresh-clone-safe tests from tests bound to this host.

A host-bound test runs only where its tools, folders or storage exist. Setting
SHAFFY_SKIP_HOST_TESTS=1 skips all of them, which matches CI as long as CI installs
the tools the remaining tests need, including the declared Ansible controller
and collections. Controller tests use synthetic settings and temporary files;
they do not require this machine's configuration.
"""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
# Every test module imports this one, so that no test, not even one of changed code, writes to the state of
# the person who runs it. mise keeps the real folder, which holds the configurations that person trusts.
STATE = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state')
os.environ.setdefault('MISE_STATE_DIR', str(STATE / 'mise'))
_state = tempfile.TemporaryDirectory(prefix='shaffy-tests-state-')
os.environ['XDG_STATE_HOME'] = _state.name
SKIP_HOST = os.environ.get('SHAFFY_SKIP_HOST_TESTS') == '1'


def artifacts_dir():
    """The untracked scratch folder some tests use; created on demand."""
    path = ROOT / 'artifacts'
    path.mkdir(exist_ok=True)
    return path


def _reflink_supported(directory):
    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        source = Path(temporary) / 'source'
        source.write_bytes(b'reflink probe')
        result = subprocess.run(
            ['cp', '--reflink=always', str(source), str(source) + '.copy'], capture_output=True, check=False
        )
        return result.returncode == 0


def serial(test):
    """Run this test or class alone, after the parallel ones (tests/runner.py): for
    measurements that a busy machine would skew."""
    test.shaffy_serial = True
    return test


@contextmanager
def disk_order():
    """What a power cut could undo, in the order it is made safe: ('sync', the text or the folder that was
    synchronized) and ('rename', the name a file got)."""
    order, fsync, replace = [], os.fsync, os.replace

    def record_sync(descriptor):
        path = Path(os.readlink(f'/proc/self/fd/{descriptor}'))
        order.append(('sync', path if path.is_dir() else path.read_text()))
        fsync(descriptor)

    def record_rename(source, target):
        order.append(('rename', Path(target).name))
        replace(source, target)

    with mock.patch('os.fsync', record_sync), mock.patch('os.replace', record_rename):
        yield order


def host_test(reason, *, tools=(), paths=(), reflink=False):
    """Skip unless every tool and path exists (and reflink copies work, if asked)."""
    missing = [tool for tool in tools if shutil.which(tool) is None]
    missing += [str(path) for path in paths if not Path(path).exists()]
    if reflink and not missing and not _reflink_supported(artifacts_dir()):
        missing.append('reflink-capable storage under artifacts/')
    if SKIP_HOST:
        return unittest.skip(f'host-bound ({reason}); SHAFFY_SKIP_HOST_TESTS=1')
    return unittest.skipIf(bool(missing), f'host-bound ({reason}); missing: {", ".join(missing)}')


def vendor_profile(
    supplement, profile_id, files, *, source='https://github.com/example/profiles', commit='0' * 40, ref='HEAD'
):
    """Vendor a synthetic profile into SUPPLEMENT as `./bin/shaffy profile add` leaves one: exactly
    FILES ({path: text or bytes}) under profiles/OWNER/NAME, and a lock entry with their digests."""
    from shaffy import profiles, vendor

    content = {name: text.encode() if isinstance(text, str) else text for name, text in files.items()}
    locked = profiles.Locked(
        profile_id,
        source,
        profile_id.split('/')[1],
        ref,
        commit,
        {name: hashlib.sha256(data).hexdigest() for name, data in content.items()},
    )
    folder = Path(supplement) / profiles.FOLDER / profile_id
    shutil.rmtree(folder, ignore_errors=True)
    for name, data in content.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    lock, problems = profiles.read_lock(supplement)
    assert not problems, problems
    vendor._write_lock(supplement, {**lock, profile_id: locked})
    return locked
