"""Exercise backup scope, retention with its guards, and restore verification with a real restic.

Every repository is a new one in a temporary folder, named explicitly in the settings.
"""

import base64
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import host_test
from shaffy import backup as records

PATH = ROOT / 'home/private_dot_local/bin/executable_restic-home'
loader = importlib.machinery.SourceFileLoader('home_backup', str(PATH))
spec = importlib.util.spec_from_loader(loader.name, loader)
module = importlib.util.module_from_spec(spec)
loader.exec_module(module)

SETTINGS = {
    'home': '/home/tester',
    'host': 'laptop',
    'tags': ['automatic', 'shaffy'],
    'repository': 'sftp:restic-home-nas:repository',
    'repository_id': None,
    'retention': {'daily': 14, 'weekly': 8, 'monthly': 12},
}


def openssl(*arguments, data):
    return subprocess.run(['/usr/bin/openssl', *arguments], input=data, capture_output=True, check=True).stdout


def derive(password, key):
    """The keys restic derives from the password for a key file: AES-256, and Poly1305's K and R."""
    derived = hashlib.scrypt(
        password, salt=base64.b64decode(key['salt']), n=key['N'], r=key['r'], p=key['p'], maxmem=2**28, dklen=64
    )
    return derived[:32].hex(), derived[32:48].hex(), derived[48:].hex()


def seal(text, aes, mac_k, mac_r, nonce):
    """TEXT as restic stores it: encrypted with AES-256-CTR and signed with Poly1305-AES (its design document)."""
    data = openssl('enc', '-aes-256-ctr', '-iv', nonce.hex(), '-K', aes, data=text)
    pad = openssl('enc', '-aes-128-ecb', '-nopad', '-K', mac_k, data=nonce).hex()
    return nonce + data + openssl('mac', '-binary', '-macopt', f'hexkey:{mac_r}{pad}', 'Poly1305', data=data)


def make_the_password_cheap(repository, password):
    """Lower the cost of deriving the repository's key: half a second in every restic command, which
    was most of the time these tests took. The master key and everything under it stay the same.

    The key file holds the master key, sealed with the keys derived from the password.
    """
    [path] = (repository / 'keys').iterdir()
    key = json.loads(path.read_text())
    sealed = base64.b64decode(key['data'])
    nonce, text = sealed[:16], sealed[16:-16]
    master = openssl('enc', '-aes-256-ctr', '-iv', nonce.hex(), '-K', derive(password, key)[0], data=text)
    cheap = key | {'N': 2, 'p': 1}
    data = seal(master, *derive(password, cheap), nonce)
    content = json.dumps(cheap | {'data': base64.b64encode(data).decode()})
    path.unlink()
    (path.parent / hashlib.sha256(content.encode()).hexdigest()).write_text(content)


class BackupScope(unittest.TestCase):
    def test_other_hosts_paths_and_tags_are_rejected(self):
        valid = {'hostname': 'laptop', 'paths': ['/home/tester'], 'tags': ['automatic', 'shaffy']}
        module.verify_snapshot(valid, SETTINGS)
        for override in [
            {'hostname': 'another-host'},
            {'paths': ['/home/old']},
            {'paths': ['/home/tester', '/etc']},
            {'tags': ['automatic']},
            {'tags': None},
        ]:
            with self.subTest(override=override), self.assertRaises(RuntimeError):
                module.verify_snapshot({**valid, **override}, SETTINGS)

    def test_retention_is_scoped_and_follows_the_settings(self):
        arguments = module.retention_args({**SETTINGS, 'retention': {'daily': 7, 'weekly': 4, 'monthly': 6}})
        self.assertEqual(
            arguments[:8],
            ['forget', '--host', 'laptop', '--path', '/home/tester', '--tag', 'automatic,shaffy', '--group-by'],
        )
        self.assertEqual(arguments[-6:], ['--keep-daily', '7', '--keep-weekly', '4', '--keep-monthly', '6'])

    def test_missing_or_failed_backup_has_no_success_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'log'
            path.write_text('{"message_type":"status"}\n')
            with self.assertRaises(RuntimeError):
                module.parse_backup_summary(path)

    def test_snapshot_times_compare_with_the_file_system_in_microseconds(self):
        self.assertEqual(module.mtime_us('2026-09-24T06:14:52.705913113+02:00'), 1790223292705913)
        self.assertEqual(module.mtime_us('2026-09-24T04:14:52Z'), 1790223292000000)
        with self.assertRaisesRegex(RuntimeError, 'Unexpected snapshot time'):
            module.mtime_us('yesterday')

    def test_the_paths_restic_could_not_read_are_named_once_and_shortened(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / 'log'
            lines = ['a warning', '[]', '{"message_type":"status","item":"/no"}']
            lines += [f'{{"message_type":"error","during":"scan","item":"{name}"}}' for name in ('/no', '/a')]
            lines += [f'{{"message_type":"error","during":"archival","item":"/{name}"}}' for name in 'aabcd']
            log.write_text('\n'.join(lines))
            self.assertEqual(module.parse_unreadable(log), ['/a', '/b', '/c', '/d'])
        for paths, shown in (
            ([], 'could not read every file. The'),
            (['/a', '/b', '/c'], "could not read '/a', '/b', '/c'. The"),
            (['/a', '/b', '/c', '/d'], "could not read '/a', '/b', '/c', .... The"),
        ):
            self.assertIn(shown, str(module.IncompleteError('f' * 64, paths)))

    def test_a_receipt_is_on_the_disk_before_it_gets_its_name(self):
        synced, flush = [], os.fsync

        def fsync(descriptor):
            synced.append(Path(f'/proc/self/fd/{descriptor}').read_text())
            flush(descriptor)

        with tempfile.TemporaryDirectory() as temp, mock.patch('os.fsync', fsync):
            path = Path(temp) / 'last-success.json'
            module.save_json(path, {'status': 'verified'})
            self.assertEqual(synced, [path.read_text()])

    def test_the_receipt_is_read_from_the_state_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            config = home / '.config/restic-home'
            config.mkdir(parents=True)
            for name in ['password', 'id_ed25519', 'ssh_config', 'known_hosts', 'excludes']:
                (config / name).write_text('fixture\n')
            backup = module.Backup(home, {**SETTINGS, 'home': str(home)})
            self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in (backup.cache, backup.state)}, {0o700})
            with self.assertRaisesRegex(RuntimeError, 'no verified backup yet'):
                backup.last_receipt()
            (backup.state / 'last-success.json').write_text('{"snapshot_id": "own"}')
            self.assertEqual(backup.last_receipt()['snapshot_id'], 'own')
            for spoil in (lambda path: path.symlink_to('id_ed25519'), lambda path: None):
                (config / 'password').unlink()
                spoil(config / 'password')
                with self.assertRaisesRegex(RuntimeError, 'Missing or unexpected backup configuration: password'):
                    module.Backup(home, backup.settings)

    def test_settings_rendered_for_another_home_are_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / '.config/restic-home').mkdir(parents=True)
            (home / '.config/restic-home/backup.json').write_text(json.dumps(SETTINGS))
            with self.assertRaises(RuntimeError):
                module.load_settings(home)


class StatusTests(unittest.TestCase):
    """What `./bin/shaffy status` says for each state restic-home can leave."""

    NOW = datetime(2026, 5, 20, 12, tzinfo=UTC)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def at(self, **ago):
        return (self.NOW - timedelta(**ago)).isoformat()

    def verified(self, **ago):
        receipt = {'completed_at': self.at(**ago), 'snapshot_id': str(ago)}
        (self.directory / 'last-success.json').write_text(json.dumps(receipt))

    def unverified(self, since, **fields):
        after = json.loads((self.directory / 'last-success.json').read_text())['snapshot_id']
        record = {'after': after, 'since': since, 'started_at': self.at(hours=1), 'error': None, **fields}
        (self.directory / 'unverified.json').write_text(json.dumps(record))

    def report(self, scheduled=True):
        return '\n'.join(records.report(self.directory, scheduled, self.NOW))

    def test_a_recent_backup_is_one_line(self):
        self.verified(hours=9)
        self.assertRegex(self.report(), r'^Home backup: last verified 2026-05-\d\d \d\d:\d\d, less than a day ago$')

    def test_a_laptop_that_was_off_for_two_weeks_gives_no_alarm(self):
        self.verified(days=14)
        self.assertIn('14 days ago\n  No later run is on record. After this machine was off', self.report())
        self.assertNotIn('OVERDUE', self.report())
        self.unverified(self.at(hours=1))  # the timer caught up after the login
        self.assertIn('has not finished', self.report())
        self.assertNotIn('OVERDUE', self.report())
        self.verified(minutes=1)  # and the backup was verified
        self.assertEqual(self.report().count('\n'), 0)

    def test_runs_that_fail_for_days_are_overdue_and_name_the_reason(self):
        self.verified(days=5)
        self.unverified(self.at(days=4), error='restic stopped with exit status 1')
        self.assertIn('OVERDUE, last verified', self.report())
        self.assertIn('failed: restic stopped with exit status 1', self.report())
        self.assertIn('run restic-home backup', self.report())
        self.verified(days=2)  # the failures are older than a verified backup
        self.assertNotIn('OVERDUE', self.report())

    def test_backups_that_were_never_scheduled_or_made_are_not_mentioned(self):
        self.assertEqual(self.report(scheduled=False), '')
        self.verified(days=400)  # made by hand; no timer is late
        self.assertRegex(self.report(scheduled=False), r'^Home backup: last verified .*, 400 days ago$')

    def test_a_missing_or_damaged_receipt_of_scheduled_backups_is_named(self):
        for content in (None, '', '[]', '{"completed_at": 1}'):
            with self.subTest(content=content):
                if content is not None:
                    (self.directory / 'last-success.json').write_text(content)
                self.assertEqual(self.report(), 'Home backup: no verified backup on record\n  Run restic-home backup.')

    def upkeep(self, mode, since, error=None):
        record = {'after': None, 'since': since, 'started_at': self.at(hours=1), 'error': error}
        (self.directory / f'{mode}.json').write_text(json.dumps(record))

    def test_a_maintenance_or_check_that_keeps_failing_is_named_while_backups_go_on(self):
        self.verified(hours=9)
        self.upkeep('maintenance', self.at(days=30), 'restic stopped with exit status 11')
        report = self.report()
        self.assertRegex(report, r'\n  No maintenance has succeeded since 2026-04-\d\d \d\d:\d\d, 30 days ago: restic')
        for part in ('exit status 11', 'restic-home-maintenance.service', 'run restic-home maintenance.'):
            self.assertIn(part, report)
        self.assertNotIn('No check', report)
        self.upkeep('check', self.at(hours=1))  # under way, or killed
        self.assertRegex(self.report(), r'No check has succeeded since .* and has not finished\.$')
        (self.directory / 'maintenance.json').write_text('[]')
        self.assertNotIn('No maintenance', self.report())

    def test_a_receipt_from_the_future_is_not_taken_for_a_recent_backup(self):
        self.verified(days=-30)
        self.assertIn('in the future: check the clock', self.report())
        self.unverified(self.at(days=4), error='restic stopped with exit status 1')
        for part in ('OVERDUE', 'in the future: check the clock', 'failed: restic stopped with exit status 1'):
            self.assertIn(part, self.report())


@host_test("a real restic; CI's system job runs these, tests/container/system.sh", paths=('/usr/bin/restic',))
class RealRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.home = root / 'home'
        self.config = self.home / '.config/restic-home'
        self.config.mkdir(parents=True)
        for name in ['password', 'id_ed25519', 'ssh_config', 'known_hosts']:
            (self.config / name).write_text('fixture\n')
        (self.config / 'excludes').write_text('$HOME/.cache\n$HOME/Projects/database\n')
        for relative, data in (
            ('Documenten/notes.md', b'# notes\n'),
            ('Documenten/brief.odt', bytes(range(256)) * 40),
            ('Projects/site/index.html', b'<p>hi</p>\n'),
            ('Projects/database/table.db', b'never sampled\n'),
            ('.ssh/id_ed25519', b'never sampled either\n'),
        ):
            path = self.home / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.settings = {**SETTINGS, 'home': str(self.home), 'repository': str(root / 'repository')}
        self.locks = root / 'repository/locks'
        self.backup = self.client()
        self.backup.run('init', stdout=subprocess.DEVNULL)
        make_the_password_cheap(root / 'repository', b'fixture')

    def client(self, **changes):
        backup = module.Backup(self.home, {**self.settings, **changes})
        backup.command[backup.command.index('5m')] = '0s'  # a lock that stays would take five minutes each time
        # What restic prints for a person would end up between the results of the tests.
        backup.run = lambda *args, **kwargs: module.Backup.run(
            backup, *args, **{'stdout': subprocess.DEVNULL, **kwargs}
        )
        return backup

    def pinned(self, **changes):
        return self.client(repository_id=self.backup.repository(allow_unpinned=True), **changes)

    def older(self, *times, host='laptop', tags='automatic,shaffy'):
        """Add a snapshot for each of TIMES, as earlier runs left them; returns their IDs."""
        found = []
        for moment in times:
            arguments = ['--json', '--time', moment, '--host', host, '--tag', tags, str(self.home / 'Documenten')]
            if host == 'laptop':
                arguments[-1] = str(self.home)
            output = self.backup.run('backup', *arguments, stdout=subprocess.PIPE).stdout
            found.append(json.loads(output.splitlines()[-1])['snapshot_id'])
        return found

    def stored(self):
        return {snapshot['id'] for snapshot in self.backup.json('snapshots', '--json')}

    def misbehaving(self, script):
        """A client whose restic is a shell script; the real one is /usr/bin/restic."""
        path = Path(self.temporary.name) / 'misbehaving-restic'
        path.write_text(f'#!/bin/sh\n{script}\nexec /usr/bin/restic "$@"\n')
        path.chmod(0o700)
        backup = self.pinned()
        backup.command = [str(path)]
        return backup

    def restic_home(self, mode, **environment):
        """The command as the units run it, with a setting of another repository in its environment."""
        return subprocess.run(
            ['/usr/bin/python3', str(PATH), mode],
            env={
                'HOME': str(self.home),
                'PATH': '/usr/bin',
                'RESTIC_PASSWORD_COMMAND': '/usr/bin/false',
                **environment,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def leave_a_lock(self, *, exclusive=False, hostname=None, age=timedelta(0)):
        """The file of a lock as restic writes it, of a process that has ended; on this machine without HOSTNAME."""
        master = self.backup.json('cat', 'masterkey', '--no-lock')
        keys = (master['encrypt'], master['mac']['k'], master['mac']['r'])
        ended = subprocess.Popen(['/usr/bin/true'])
        ended.wait()
        lock = {
            'time': (datetime.now(UTC) - age).isoformat(),
            'exclusive': exclusive,
            'hostname': hostname or os.uname().nodename,
            'username': 'tester',
            'pid': ended.pid,
        }
        data = seal(json.dumps(lock).encode(), *(base64.b64decode(key).hex() for key in keys), os.urandom(16))
        path = self.locks / hashlib.sha256(data).hexdigest()
        path.write_bytes(data)
        return path

    def running_restic(self):
        """A restic that holds its lock because its input does not end, and the file of that lock."""
        process = subprocess.Popen(
            [*self.backup.command, 'backup', '--stdin'],
            env=self.backup.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
        )
        self.addCleanup(process.stdin.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 30
        # restic writes the file under a temporary, longer name first.
        while not (locks := [path for path in self.locks.iterdir() if len(path.name) == 64]):
            self.assertLess(time.monotonic(), deadline, 'restic made no lock')
            time.sleep(0.01)
        return process, locks[0]

    def lock_a_folder(self):
        folder = self.home / 'Projects/closed'
        folder.mkdir()
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        return folder

    def test_an_unpinned_repository_only_allows_inspection(self):
        repo_id = self.backup.repository(allow_unpinned=True)
        self.assertRegex(repo_id, '^[0-9a-f]{64}$')
        with self.assertRaisesRegex(RuntimeError, 'no repository ID yet'):
            self.backup.repository()
        with self.assertRaisesRegex(RuntimeError, 'differs'):
            self.client(repository_id='0' * 64).repository()
        # inspect shows the repository it finds even when the settings pin another one.
        self.assertEqual(self.client(repository_id='0' * 64).repository(allow_unpinned=True), repo_id)
        with self.assertRaisesRegex(RuntimeError, 'already exists'):
            self.backup.init()
        with self.assertRaisesRegex(RuntimeError, 'already name a repository'):
            self.pinned().init()

    def test_a_new_repository_is_made_and_its_identity_shown(self):
        backup = self.client(repository=str(Path(self.temporary.name) / 'new'))
        with redirect_stdout(io.StringIO()) as printed:
            backup.init()
        self.assertEqual(json.loads(printed.getvalue())['repository_id'], backup.repository(allow_unpinned=True))

    def test_a_backup_that_fails_or_restores_something_else_is_not_verified(self):
        marker = self.backup.state / 'marker'
        for script, message in {
            '[ "$1" = backup ] && { /usr/bin/restic "$@"; exit 1; }': 'did not complete cleanly .exit 1.',
            f'[ "$1 $3" = "dump {marker}" ] && {{ echo other; exit; }}': 'does not match its recorded content',
            f'[ "$1" = dump ] && [ "$3" != "{marker}" ] && {{ echo other; exit; }}': 'differs from the unchanged file',
        }.items():
            with self.subTest(message):
                backup = self.misbehaving(script)
                with self.assertRaisesRegex(RuntimeError, message):
                    backup.attempt()
                self.assertFalse(backup.receipt.exists())
                self.assertRegex(json.loads(backup.unverified.read_text())['error'], message)

    def test_another_repository_gets_no_backup_and_the_attempt_is_on_record_from_its_start(self):
        backup = self.client(repository_id='f' * 64)
        with self.assertRaisesRegex(RuntimeError, 'identity differs'):
            backup.attempt()
        self.assertEqual(self.stored(), set())
        backup = self.misbehaving(
            'grep -q \'"error": null\' "$HOME/.local/state/shaffy/home-backup/unverified.json"; exit 7$?'
        )
        backup.env['HOME'] = str(self.home)
        with self.assertRaises(subprocess.CalledProcessError):
            backup.attempt()
        self.assertEqual(json.loads(backup.unverified.read_text())['error'], 'restic stopped with exit status 70')

    def test_only_an_exact_snapshot_of_this_home_is_verified(self):
        [other] = self.older('2026-03-02 01:15:00', host='old-laptop')
        with self.assertRaisesRegex(RuntimeError, 'full, exact snapshot ID'):
            self.backup.verify('latest', [])
        with self.assertRaisesRegex(RuntimeError, 'outside this home'):
            self.backup.verify(other, [])
        foreign = [{'id': other, 'hostname': 'old-laptop'}]
        with (
            mock.patch.object(self.backup, 'json', return_value=foreign),
            self.assertRaisesRegex(RuntimeError, 'outside this home'),
        ):
            self.backup.snapshots()

    def test_three_unchanged_files_are_sampled_past_the_ones_that_cannot_be(self):
        folder = self.home / 'Documenten'
        good = [folder / f'good-{number}' for number in range(4)]
        names = ['empty', 'large', 'recent', 'moving', 'gone', 'unsaved']
        empty, large, recent, moving, gone, unsaved = (folder / name for name in names)
        for path in (*good, recent, moving, gone):
            path.write_text(path.name)
        empty.touch()
        large.write_text('x' * 100)
        for path in (*good, empty, large, moving, gone):
            os.utime(path, ns=(10**9, 10**9))
        [snapshot] = self.older('2026-03-02 01:15:00')
        gone.unlink()
        unsaved.write_text('unsaved')
        os.utime(unsaved, ns=(10**9, 10**9))
        walk = [None, gone, empty, large, recent, unsaved, moving, good[0], good[0], *good[1:], None]
        read = module.sha256

        def reading(path):
            if path == moving:
                moving.write_text('moved on')
            return read(path)

        with (
            mock.patch.object(self.backup, 'candidate', side_effect=walk),
            mock.patch.object(module, 'SAMPLE_LIMIT', 99),
            mock.patch.object(module, 'sha256', reading),
        ):
            samples = self.backup.random_samples(snapshot, 10**9)
        self.assertEqual([sample['path'] for sample in samples], [str(path) for path in good[:3]])

    def test_no_sample_comes_from_a_link_a_hidden_or_an_excluded_path(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            for name in ('.hidden', 'excluded-file', 'excluded/file'):
                (home / name).parent.mkdir(exist_ok=True)
                (home / name).touch()
            (home / 'link').symlink_to(PATH)
            (home / 'linked-folder').symlink_to(ROOT)
            os.mkfifo(home / 'pipe')
            excluded = [home / 'excluded-file', home / 'excluded']
            with mock.patch.object(self.backup, 'home', home):
                self.assertEqual({self.backup.candidate(excluded) for _ in range(50)}, {None})
                (home / 'pipe').unlink()
                (home / 'file').touch()
                self.assertEqual(self.backup.candidate(excluded), home / 'file')

    def test_backup_is_verified_by_marker_and_random_unchanged_files(self):
        backup = self.pinned()
        # An older snapshot of another host must never enter this home's retention.
        backup.run('backup', '--host', 'old-laptop', '--tag', 'automatic', str(self.home), stdout=subprocess.DEVNULL)
        backup.backup()
        receipt = json.loads((backup.state / 'last-success.json').read_text())
        self.assertEqual(receipt['status'], 'verified')
        marker, *randoms = receipt['samples']
        self.assertEqual(marker['path'], str(backup.state / 'marker'))
        self.assertGreaterEqual(receipt['random_samples'], 1)
        self.assertEqual(receipt['verified_samples'], 1 + len(randoms))
        for sample in randoms:  # never hidden or excluded paths, whose hashes would leak or mislead
            relative = Path(sample['path']).relative_to(self.home)
            self.assertFalse(any(part.startswith('.') for part in relative.parts), relative)
            self.assertNotEqual(relative.parts[:2], ('Projects', 'database'))
        self.assertEqual(len(backup.snapshots()), 1)
        self.assertEqual(len(backup.json('snapshots', '--json')), 2)
        backup.retention()
        result = backup.json(*module.retention_args(backup.settings), '--dry-run', '--json')
        ids = {s['id'] for group in result for key in ('keep', 'remove') for s in (group.get(key) or [])}
        self.assertEqual(ids, {receipt['snapshot_id']})
        self.assertEqual(backup.verify(receipt['snapshot_id'], receipt['samples']), len(receipt['samples']))
        # Corrupted expected samples fail, rather than merely trusting a saved receipt.
        receipt['samples'][0]['sha256'] = '0' * 64
        with self.assertRaises(RuntimeError):
            backup.verify(receipt['snapshot_id'], receipt['samples'])

    def test_a_file_changed_after_the_backup_is_not_sampled(self):
        backup = self.pinned()
        backup.backup()
        snapshot = json.loads((backup.state / 'last-success.json').read_text())['snapshot_id']
        for path in (
            self.home / 'Documenten/notes.md',
            self.home / 'Documenten/brief.odt',
            self.home / 'Projects/site/index.html',
        ):
            path.write_bytes(b'changed\n')
            os.utime(path, ns=(1, 1))  # older than the run, but no longer what the snapshot holds
        self.assertEqual(backup.random_samples(snapshot, 10**18), [])

    def test_maintenance_removes_what_the_policy_drops_and_nothing_else(self):
        others = self.older('2026-03-02 01:15:00', '2026-03-02 02:15:00', host='old-laptop')
        others += self.older('2026-03-02 01:15:00', '2026-03-02 02:15:00', tags='automatic')
        dropped, kept = self.older('2026-03-02 01:15:00', '2026-03-02 02:15:00')
        [oldest] = self.older('2026-02-02 01:15:00')
        backup = self.pinned()
        backup.backup()
        backup.retention()
        self.assertIn(dropped, self.stored())  # the plan alone removes nothing
        with mock.patch.object(backup, 'run', wraps=backup.run) as run:
            backup.retention(apply=True)
        self.assertEqual(run.call_args.args, ('check',))
        self.assertEqual(self.stored(), {*others, kept, oldest, backup.last_receipt()['snapshot_id']})

    def test_each_guard_of_the_maintenance_stops_it_before_anything_is_removed(self):
        self.older('2026-02-02 01:15:00', '2026-03-02 01:15:00', '2026-03-02 02:15:00')
        backup = self.pinned()
        with self.assertRaisesRegex(RuntimeError, 'no verified backup yet'):
            backup.retention(apply=True)
        backup.backup()
        receipt, before = backup.last_receipt(), self.stored()
        for change, message in (
            ({'status': 'failed'}, 'Verify a successful backup'),
            ({'repository_id': 'f' * 64}, 'Verify a successful backup'),
            ({'snapshot_id': 'f' * 64}, 'last verified backup is missing; run restic-home backup'),
        ):
            with self.subTest(change=change):
                module.save_json(backup.receipt, receipt | change)
                with self.assertRaisesRegex(RuntimeError, message):
                    backup.retention(apply=True)
                self.assertEqual(self.stored(), before)
        module.save_json(backup.receipt, receipt)
        backup.retention(apply=True)
        self.assertEqual(len(self.stored()), len(before) - 1)

    def test_a_plan_that_names_a_snapshot_outside_this_home_removes_nothing(self):
        [other] = self.older('2026-03-02 01:15:00', host='old-laptop')
        backup = self.pinned()
        backup.backup()
        before, read = self.stored(), backup.json
        foreign = next(s for s in read('snapshots', '--json') if s['id'] == other)
        own = next(s for s in read('snapshots', '--json') if s['id'] != other)
        for planned, message in ((foreign, 'outside this home'), ({**own, 'id': 'f' * 64}, 'unexpected snapshot')):

            def planning(*arguments, planned=planned):
                return [{'remove': [planned]}] if arguments[0] == 'forget' else read(*arguments)

            with (
                self.subTest(message=message),
                mock.patch.object(backup, 'json', planning),
                self.assertRaisesRegex(RuntimeError, message),
            ):
                backup.retention(apply=True)
            self.assertEqual(self.stored(), before)

    def on_days_from(self, start):
        """A client, and a function that runs a step of it as on a later day, which its snapshots carry."""
        dated = Path(self.temporary.name) / 'restic-on-a-day'
        dated.write_text(
            '#!/bin/sh\n[ "$1" = backup ] || exec /usr/bin/restic "$@"\nexec /usr/bin/restic "$@" --time "$RUN_TIME"\n'
        )
        dated.chmod(0o700)
        backup = self.pinned()
        backup.command = [str(dated)]

        def run(day, step):
            now = start + timedelta(days=day)
            backup.env['RUN_TIME'] = f'{now:%Y-%m-%d %H:%M:%S}'
            with mock.patch.object(module, 'datetime', mock.Mock(wraps=datetime, now=lambda zone: now)):
                step()

        return backup, run

    def test_no_failed_run_costs_an_older_verified_backup_its_place(self):
        [oldest] = self.older('2026-02-02 01:15:00')  # else the policy keeps the first verified one as the oldest
        backup, run = self.on_days_from(datetime(2026, 5, 1, 1, 15, tzinfo=UTC))
        folder, verified = self.lock_a_folder(), []
        folder.chmod(0o700)
        for day in range(2):
            run(day, backup.attempt)
            verified.append(backup.last_receipt()['snapshot_id'])
            with (
                mock.patch.object(backup, 'verify', side_effect=RuntimeError('killed')),
                self.assertRaisesRegex(RuntimeError, 'killed'),
            ):
                run(day + 0.2, backup.attempt)
            folder.chmod(0)
            with self.assertRaises(module.IncompleteError):
                run(day + 0.4, backup.attempt)
            folder.chmod(0o700)
        backup.retention()
        self.assertEqual(len(self.stored()), 7)  # the plan alone changes nothing
        backup.retention(apply=True)
        left = self.stored()
        self.assertLessEqual({oldest, *verified}, left)
        self.assertEqual(len(left), 6)  # and one of the failed runs of each day, but the oldest, as the policy says
        recorded = json.loads(backup.unverified.read_text())['incomplete']['snapshot_id']
        self.assertIn(recorded, left)  # the newest incomplete one, which status names by its new ID
        backup.retention(apply=True)
        self.assertEqual(self.stored(), left)

    def test_a_receipt_of_an_earlier_release_or_another_repository_marks_no_older_snapshot(self):
        before = set(self.older('2026-02-02 01:15:00', '2026-03-02 01:15:00'))
        backup = self.pinned()
        backup.retention()
        backup.backup()
        receipt = backup.last_receipt()
        del receipt['verified_snapshots']
        module.save_json(backup.receipt, receipt)
        backup.retention(apply=True)
        self.assertLessEqual(before, self.stored())
        backup.backup()
        self.assertEqual(
            backup.last_receipt()['verified_snapshots'], [receipt['snapshot_id'], backup.last_receipt()['snapshot_id']]
        )
        module.save_json(backup.receipt, receipt | {'repository_id': 'f' * 64})
        backup.backup()
        self.assertEqual(backup.last_receipt()['verified_snapshots'], [backup.last_receipt()['snapshot_id']])

    def test_failures_after_a_backup_that_was_made_with_a_clock_ahead_count_from_the_first(self):
        backup, run = self.on_days_from(datetime(2026, 5, 1, 1, 15, tzinfo=UTC))
        run(300, backup.attempt)
        backup.settings['repository_id'] = 'f' * 64
        for day in (1, 5):
            with self.assertRaisesRegex(RuntimeError, 'identity differs'):
                run(day, backup.attempt)
        now = datetime(2026, 5, 6, 9, tzinfo=UTC)
        self.assertIn('OVERDUE', '\n'.join(records.report(backup.state, True, now)))

    def test_twenty_incomplete_days_leave_the_last_verified_backup_and_a_way_out(self):
        self.older('2026-02-02 01:15:00')  # else the policy keeps the verified one as the oldest
        start = datetime(2026, 5, 1, 1, 15, tzinfo=UTC)
        backup, run = self.on_days_from(start)

        def status(day):
            return '\n'.join(records.report(backup.state, True, start + timedelta(days=day, hours=8)))

        run(0, backup.attempt)
        verified = backup.last_receipt()['snapshot_id']
        self.assertEqual(status(0).count('\n'), 0)
        folder = self.lock_a_folder()
        for day in range(20):  # the first on the day of the verified backup itself
            with self.assertRaisesRegex(module.IncompleteError, 'Projects/closed.*backup.excludes'):
                run(day + 0.1, backup.attempt)
            if day % 7 == 6:
                backup.retention(apply=True)
        backup.retention(apply=True)
        self.assertIn(verified, self.stored())
        self.assertEqual(backup.last_receipt()['snapshot_id'], verified)
        self.assertLess(len(self.stored()), 20)  # the maintenance did prune
        backup.verify(verified, backup.last_receipt()['samples'])
        newest = max(backup.snapshots(), key=lambda snapshot: snapshot['time'])['id']
        report = status(19)
        for part in ('OVERDUE, last verified', '19 days ago', str(folder), f'{newest[:8]} (', 'restic-home backup'):
            self.assertIn(part, report)
        # The way out the message names: leave the folder out, or make it readable.
        excludes = backup.config / 'excludes'
        before = excludes.read_text()
        excludes.write_text(before + f'$HOME/{folder.relative_to(self.home)}\n')
        backup.env['HOME'] = str(self.home)
        run(20, backup.attempt)
        self.assertEqual(status(20).count('\n'), 0)
        excludes.write_text(before)
        folder.chmod(0o700)
        run(21, backup.attempt)
        self.assertEqual(status(21).count('\n'), 0)
        backup.retention(apply=True)
        self.assertIn(backup.last_receipt()['snapshot_id'], self.stored())

    def test_the_command_records_a_failure_and_ends_an_incomplete_run_with_the_status_the_unit_stops_at(self):
        (self.config / 'backup.json').write_text(json.dumps({**self.settings, 'repository_id': 'f' * 64}))
        failed = self.restic_home('backup')  # as when the server is away: before anything is backed up
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('failed: Repository identity differs', '\n'.join(records.report(self.backup.state, True)))
        (self.config / 'backup.json').write_text(json.dumps(self.pinned().settings))
        folder = self.lock_a_folder()
        incomplete = self.restic_home('backup')
        self.assertEqual(incomplete.returncode, module.EXIT_INCOMPLETE, incomplete.stderr)
        self.assertIn(str(folder), incomplete.stderr)
        self.assertFalse(self.backup.receipt.exists())
        self.assertIn(str(folder), '\n'.join(records.report(self.backup.state, True)))
        unit = (ROOT / 'home/dot_config/systemd/user/restic-home-backup.service').read_text()
        self.assertIn(f'\nRestartPreventExitStatus={module.EXIT_INCOMPLETE}\n', unit)
        folder.chmod(0o700)
        self.assertEqual(self.restic_home('backup').returncode, 0)
        self.assertEqual(len(records.report(self.backup.state, True)), 1)
        self.assertEqual(self.restic_home('maintenance').returncode, 0)

    def test_each_mode_of_the_command_does_what_its_name_says(self):
        [other] = self.older('2026-03-02 01:15:00', host='old-laptop')
        self.older('2026-02-02 01:15:00', '2026-03-02 01:15:00', '2026-03-02 02:15:00')
        (self.config / 'backup.json').write_text(json.dumps(self.pinned().settings))

        def shown(mode):
            done = self.restic_home(mode)
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout

        self.assertNotEqual(self.restic_home('status').returncode, 0)
        before = self.stored()
        self.assertGreater(json.loads(shown('dry-run'))['files'], 0)
        self.assertEqual((self.stored(), self.backup.receipt.exists()), (before, False))
        shown('backup')
        receipt = self.backup.last_receipt()
        del receipt['samples'], receipt['verified_snapshots']
        self.assertEqual(json.loads(shown('status')), receipt)
        inspected = json.loads(shown('inspect'))
        self.assertTrue(inspected['matches_settings'])
        self.assertEqual({s['id'] for s in inspected['snapshots']}, self.stored())
        self.assertEqual({s['id'] for s in json.loads(shown('snapshots'))}, self.stored() - {other})
        self.assertEqual(json.loads(shown('retention-plan'))['snapshots_to_remove'], 1)
        self.assertEqual(len(self.stored()), len(before) + 1)
        self.assertEqual(json.loads(shown('verify'))['verified_samples'], receipt['verified_samples'])
        self.assertIn('no errors were found', shown('check'))
        self.assertIn('already name a repository', self.restic_home('init').stderr)
        written = [*self.backup.state.iterdir(), *self.backup.cache.glob('backup.*')]
        self.assertEqual({stat.S_IMODE(path.stat().st_mode) for path in written}, {0o600})
        [pack, *_] = (Path(self.temporary.name) / 'repository/data').glob('*/*')
        pack.chmod(0o600)
        pack.write_bytes(pack.read_bytes()[:-1] + b'x')
        self.assertNotEqual(self.restic_home('check').returncode, 0)

    def test_only_inspect_opens_a_repository_the_settings_do_not_name(self):
        for repository_id, refusal in ((None, 'name no repository ID yet'), ('f' * 64, 'identity differs')):
            (self.config / 'backup.json').write_text(json.dumps({**self.settings, 'repository_id': repository_id}))
            inspected = self.restic_home('inspect')
            self.assertFalse(json.loads(inspected.stdout)['matches_settings'], inspected.stderr)
            for mode in ('snapshots', 'dry-run', 'retention-plan', 'maintenance', 'verify', 'check'):
                with self.subTest(mode, repository_id=repository_id):
                    self.assertIn(refusal, self.restic_home(mode).stderr)

    def test_a_lock_that_a_dead_run_left_stops_nothing(self):
        backup = self.pinned()
        backup.attempt()
        for work, *mode in ((backup.attempt,), (backup.upkeep, 'maintenance'), (backup.upkeep, 'check')):
            for exclusive in (False, True):  # a backup leaves a shared lock, a maintenance an exclusive one
                self.leave_a_lock(exclusive=exclusive)
                self.leave_a_lock(exclusive=exclusive, hostname='another-machine', age=timedelta(minutes=31))
                work(*mode)
                self.assertEqual(list(self.locks.iterdir()), [])
        self.assertEqual(len(records.report(backup.state, True)), 1)

    def assert_live(self, backup, lock):
        """LOCK stops the maintenance and the check, which status tells, but no backup; and it stays."""
        before = self.stored()
        for mode in ('maintenance', 'check'):
            with self.subTest(mode), self.assertRaises(subprocess.CalledProcessError) as stopped:
                backup.upkeep(mode)
            self.assertEqual(stopped.exception.returncode, 11)
            self.assertIn(f'No {mode} has succeeded since', '\n'.join(records.report(backup.state, True)))
        self.assertEqual(self.stored(), before)
        backup.attempt()
        self.assertTrue(lock.exists())

    def test_a_live_lock_of_this_machine_stops_the_maintenance_until_its_process_ends(self):
        backup = self.pinned()
        backup.attempt()
        process, lock = self.running_restic()
        self.assert_live(backup, lock)
        process.kill()
        process.wait()
        self.assertTrue(lock.exists())
        backup.upkeep('maintenance')
        backup.upkeep('check')
        self.assertEqual(len(records.report(backup.state, True)), 1)

    def test_a_live_lock_of_another_machine_stops_the_maintenance(self):
        backup = self.pinned()
        backup.attempt()
        self.assert_live(backup, self.leave_a_lock(hostname='another-machine', age=timedelta(minutes=25)))

    def test_no_lock_is_removed_from_a_repository_the_settings_do_not_pin(self):
        stale = self.leave_a_lock(exclusive=True)
        for repository_id in (None, 'f' * 64):
            backup = self.client(repository_id=repository_id)
            for work, *mode in ((backup.attempt,), (backup.upkeep, 'maintenance'), (backup.upkeep, 'check')):
                with self.assertRaisesRegex(RuntimeError, r'backup\.repository\.id'):
                    work(*mode)
                self.assertTrue(stale.exists())

    def test_a_failed_check_stays_on_record_from_the_first_until_one_succeeds(self):
        backup = self.pinned()
        backup.attempt()
        with mock.patch.object(backup, 'run', side_effect=subprocess.CalledProcessError(1, 'restic')):
            for day in (1, 32):
                moment = datetime(2026, 5, 1, tzinfo=UTC) + timedelta(days=day)
                with (
                    mock.patch.object(module, 'datetime', mock.Mock(wraps=datetime, now=lambda zone, m=moment: m)),
                    self.assertRaises(subprocess.CalledProcessError),
                ):
                    backup.upkeep('check')
        self.assertIn('No check has succeeded since 2026-05-02', '\n'.join(records.report(backup.state, True)))
        backup.upkeep('maintenance')  # another work's success says nothing of the check
        self.assertIn('No check has succeeded since 2026-05-02', '\n'.join(records.report(backup.state, True)))
        backup.upkeep('check')
        self.assertEqual(len(records.report(backup.state, True)), 1)

    def test_a_receipt_of_another_repository_is_not_verified_against_this_one(self):
        (self.config / 'backup.json').write_text(json.dumps(self.pinned().settings))
        receipt = {'repository_id': 'f' * 64, 'snapshot_id': 'e' * 64, 'samples': []}
        self.backup.receipt.write_text(json.dumps(receipt))
        self.assertIn('Verification receipt is for a different repository', self.restic_home('verify').stderr)

    def test_a_second_operation_waits_as_long_as_its_unit_allows(self):
        (self.config / 'backup.json').write_text(json.dumps(self.pinned().settings))
        with (self.backup.cache / 'operation.lock').open('a') as lock:
            module.fcntl.flock(lock, module.fcntl.LOCK_EX)
            refused = self.restic_home('backup')
        self.assertIn('Another home-backup operation is running', refused.stderr)
        self.assertEqual(self.stored(), set())


if __name__ == '__main__':
    unittest.main()
