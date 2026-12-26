"""Exercise backup scope, retention with its guards, and restore verification with a real restic.

Every repository is a new one in a temporary folder, named explicitly in the settings.
"""

import base64
from datetime import UTC, datetime, timedelta
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from shaffy import backup as records
from support import host_test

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


def make_the_password_cheap(repository, password):
    """Lower the cost of deriving the repository's key: half a second in every restic command, which
    was most of the time these tests took. The master key and everything under it stay the same.

    restic's design document describes the format: the key file holds the master key, encrypted with
    AES-256-CTR and signed with Poly1305-AES, as nonce, text and signature.
    """
    [path] = (repository / 'keys').iterdir()
    key = json.loads(path.read_text())
    sealed = base64.b64decode(key['data'])
    nonce, text = sealed[:16], sealed[16:-16]
    counter = ('enc', '-aes-256-ctr', '-iv', nonce.hex(), '-K')
    master = openssl(*counter, derive(password, key)[0], data=text)
    cheap = key | {'N': 2, 'p': 1}
    aes, mac_k, mac_r = derive(password, cheap)
    text = openssl(*counter, aes, data=master)
    pad = openssl('enc', '-aes-128-ecb', '-nopad', '-K', mac_k, data=nonce).hex()
    signature = openssl('mac', '-binary', '-macopt', f'hexkey:{mac_r}{pad}', 'Poly1305', data=text)
    content = json.dumps(cheap | {'data': base64.b64encode(nonce + text + signature).decode()})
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

    def test_the_receipt_is_read_from_the_state_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            config = home / '.config/restic-home'
            config.mkdir(parents=True)
            for name in ['password', 'id_ed25519', 'ssh_config', 'known_hosts', 'excludes']:
                (config / name).write_text('fixture\n')
            backup = module.Backup(home, {**SETTINGS, 'home': str(home)})
            with self.assertRaisesRegex(RuntimeError, 'no verified backup yet'):
                backup.last_receipt()
            (backup.state / 'last-success.json').write_text('{"snapshot_id": "own"}')
            self.assertEqual(backup.last_receipt()['snapshot_id'], 'own')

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
        self.backup = self.client()
        self.backup.run('init', stdout=subprocess.DEVNULL)
        make_the_password_cheap(root / 'repository', b'fixture')

    def client(self, **changes):
        backup = module.Backup(self.home, {**self.settings, **changes})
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
        backup.retention(apply=True)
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

        def restic_home(mode):
            return subprocess.run(
                ['/usr/bin/python3', str(PATH), mode],
                env={'HOME': str(self.home), 'PATH': '/usr/bin'},
                capture_output=True,
                text=True,
                check=False,
            )

        failed = restic_home('backup')  # as when the server is away: before anything is backed up
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertIn('failed: Repository identity differs', '\n'.join(records.report(self.backup.state, True)))
        (self.config / 'backup.json').write_text(json.dumps(self.pinned().settings))
        folder = self.lock_a_folder()
        incomplete = restic_home('backup')
        self.assertEqual(incomplete.returncode, module.EXIT_INCOMPLETE, incomplete.stderr)
        self.assertIn(str(folder), incomplete.stderr)
        self.assertFalse(self.backup.receipt.exists())
        self.assertIn(str(folder), '\n'.join(records.report(self.backup.state, True)))
        unit = (ROOT / 'home/dot_config/systemd/user/restic-home-backup.service').read_text()
        self.assertIn(f'\nRestartPreventExitStatus={module.EXIT_INCOMPLETE}\n', unit)
        folder.chmod(0o700)
        self.assertEqual(restic_home('backup').returncode, 0)
        self.assertEqual(len(records.report(self.backup.state, True)), 1)
        self.assertEqual(restic_home('maintenance').returncode, 0)


if __name__ == '__main__':
    unittest.main()
