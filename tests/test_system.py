"""The system operation's root steps and records.

These run lib/shaffy/root_op.py in-process as the current user against a
temporary state directory with the fake snapper; the privileged container test
runs the whole route as root.
"""

from contextlib import redirect_stderr, redirect_stdout
import copy
from datetime import datetime
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from shaffy import root_op
from shaffy.capture import capture
from shaffy.loader import load
from shaffy.records import disagreements
from support import disk_order

FIXTURE = ROOT / 'tests/fixtures/supplements/comprehensive'


class RootStepTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tmp = Path(self.temporary.name)
        self.supplement = self.tmp / 'supplement'
        shutil.copytree(FIXTURE, self.supplement)
        selection = {'mode': 'supplement', 'path': str(self.supplement), 'source': 'binding'}
        self.manifest = capture(ROOT, selection, self.tmp / 'user-state', 'op-1', load)
        self.capture = Path(self.manifest['directory'])
        self.state = self.tmp / 'root-state'
        patcher = mock.patch.object(root_op, '_in_container', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_step(self, action, op='op-1', uid=4242, capture_dir=None, sha=None):
        arguments = [
            action,
            '--op',
            op,
            '--uid',
            str(uid),
            '--test-prerequisites',
            'fake',
            '--state-dir',
            str(self.state),
        ]
        if action == 'begin':
            directory = Path(capture_dir or self.capture)
            arguments += [
                '--user',
                'tester',
                '--home',
                '/home/tester',
                '--capture',
                str(directory),
                '--manifest-sha256',
                sha or hashlib.sha256((directory / 'manifest.json').read_bytes()).hexdigest(),
            ]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = root_op.main(arguments)
        return code, (json.loads(out.getvalue()) if code == 0 else None), err.getvalue()

    def record(self, uid=4242):
        return json.loads((self.state / f'targets/{uid}.json').read_text())

    def events(self, uid=4242):
        lines = (self.state / f'targets/{uid}.journal.jsonl').read_text().splitlines()
        return [json.loads(line)['event'] for line in lines]

    def test_begin_copies_verifies_and_takes_the_lock(self):
        code, result, err = self.run_step('begin')
        self.assertEqual(code, 0, err)
        copy_dir = self.state / 'ops/op-1/capture'
        self.assertEqual(
            (copy_dir / 'supplement/config.yaml').read_bytes(), (self.capture / 'supplement/config.yaml').read_bytes()
        )
        self.assertEqual(oct(copy_dir.stat().st_mode & 0o777), '0o700')
        record = self.record()
        self.assertEqual(record['pending']['op'], 'op-1')
        self.assertEqual(
            record['binding'],
            {'mode': 'supplement', 'path': str(self.supplement), 'supplement_id': 'synthetic-desktop'},
        )
        for readable in ('targets/4242.json', 'targets/4242.journal.jsonl'):  # the user side reads both
            self.assertEqual(oct((self.state / readable).stat().st_mode & 0o777), '0o644', readable)
        # The pre snapshots come before root `pending`, and the record before its journal line.
        self.assertEqual(self.events(), ['snapper-home-created', 'begin', 'phase-start'])
        journal = (self.state / 'targets/4242.journal.jsonl').read_text().splitlines()
        self.assertTrue(all(datetime.fromisoformat(json.loads(line)['at']).tzinfo for line in journal))
        self.assertEqual(result['pre'], {'root': 1, 'home': 2})
        # The play reads the verified copy, whose file references point into the copy too.
        play = json.loads(Path(result['settings_file']).read_text())['shaffy']
        self.assertTrue(all(path.startswith(str(copy_dir)) for path in play['overrides'].values()))
        self.assertTrue(play['references'])
        self.assertTrue(all(path.startswith(str(copy_dir)) for path in play['references']))
        self.assertIn('fish', play['overrides'])

    def test_a_system_operation_takes_no_dotfiles_even_broken_ones(self):
        (self.tmp / 'outside.txt').write_text('secret\n')
        (self.supplement / 'dotfiles/dot_outside').symlink_to(self.tmp / 'outside.txt')
        selection = {'mode': 'supplement', 'path': str(self.supplement), 'source': 'binding'}
        broken = capture(ROOT, selection, self.tmp / 'user-state', 'op-2', load)
        code, _result, err = self.run_step('begin', op='op-2', capture_dir=broken['directory'])
        self.assertEqual(code, 0, err)
        copied = self.state / 'ops/op-2/capture/supplement'
        self.assertEqual([path for path in copied.rglob('*') if 'dotfiles' in path.parts and path.is_file()], [])
        self.assertFalse(any(name.startswith('supplement/dotfiles/') for name in broken['files']))

    def test_finish_pairs_the_snapshots_and_completes(self):
        self.run_step('begin')
        code, result, err = self.run_step('finish')
        self.assertEqual(code, 0, err)
        self.assertEqual(result['post'], {'root': 3, 'home': 4})
        record = self.record()
        self.assertIsNone(record['pending'])
        self.assertEqual(record['last_completed_op'], 'op-1')
        self.assertEqual(record['phases']['system']['op'], 'op-1')
        self.assertEqual(self.events()[-2:], ['phase-done', 'complete'])
        log = [json.loads(line) for line in (self.state / 'targets/fake-snapshots.jsonl').read_text().splitlines()]
        self.assertEqual(
            [(e['config'], e['type'], e['pre']) for e in log],
            [('root', 'pre', None), ('home', 'pre', None), ('root', 'post', 1), ('home', 'post', 2)],
        )

    def test_finish_keeps_the_newest_ten_root_copies(self):
        for number in range(12):
            (self.state / f'ops/20000101T0000{number:02d}Z-old/capture').mkdir(parents=True)
        (self.state / 'ops/20000101T000013Z-rebind').mkdir()  # a record change's helper directory
        self.run_step('begin')
        self.run_step('finish')
        kept = sorted(p.name for p in (self.state / 'ops').iterdir())
        self.assertEqual(len(kept), 10)
        self.assertIn('op-1', kept)
        self.assertNotIn('20000101T000000Z-old', kept)
        self.assertNotIn('20000101T000013Z-rebind', kept)

    def test_an_abandoned_copy_is_never_pruned(self):
        self.run_step('begin', op='00000000T000000Z-abandoned')
        self.run_step('abandon', op='00000000T000000Z-abandoned')
        for number in range(11):
            op = f'op-{number + 10}'
            other = capture(
                ROOT,
                {'mode': 'supplement', 'path': str(self.supplement), 'source': 'binding'},
                self.tmp / 'user-state',
                op,
                load,
            )
            self.run_step('begin', op=op, capture_dir=other['directory'])
            self.run_step('finish', op=op)
        self.assertTrue((self.state / 'ops/00000000T000000Z-abandoned/capture').is_dir())

    def test_pruning_keeps_what_another_target_left_unfinished_or_abandoned(self):
        for op, uid, action in (('op-01', 4343, 'abandon'), ('op-02', 4343, None)):
            self.assertEqual(self.run_step('begin', op=op, uid=uid)[0], 0)
            if action:
                self.run_step(action, op=op, uid=uid)
        journal = self.state / 'targets/4343.journal.jsonl'
        journal.write_text('{"torn\n[]\n{"op": "op-03", "event": "complete"}\n' + journal.read_text())
        for name in ('op-03', *(f'op-1{number}' for number in range(10))):
            (self.state / f'ops/{name}/capture').mkdir(parents=True)
        (self.state / 'ops/note').touch()
        self.run_step('begin', op='op-20')
        code, _, err = self.run_step('finish', op='op-20')
        self.assertEqual((code, err), (0, ''))
        kept = {'op-01', 'op-02', 'op-20', 'note', *(f'op-1{number}' for number in range(1, 10))}
        self.assertEqual({path.name for path in (self.state / 'ops').iterdir()}, kept)

    def test_a_step_names_what_is_missing(self):
        def refusal(*arguments):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
                try:
                    code = root_op.main([*arguments, '--test-prerequisites', 'fake', '--state-dir', str(self.state)])
                except SystemExit as error:
                    code = error.code
            self.assertNotEqual(code, 0)
            return err.getvalue()

        operation = ('--op', 'op-1', '--uid', '4242')
        self.assertIn('begin needs --user, --home', refusal('begin', *operation, '--user', 'tester'))
        self.assertIn('rebind needs --mode', refusal('rebind', *operation))
        self.assertIn('no root record for uid 4242', refusal('rebind', *operation, '--mode', 'none'))
        self.assertIn('--uid', refusal('finish', '--op', 'op-1'))
        self.run_step('begin')
        self.assertIn('op-2 is not the unfinished', self.run_step('finish', op='op-2')[2])
        self.assertIn('op-2 is not the unfinished', self.run_step('abandon', op='op-2')[2])
        (self.state / 'targets/4242.journal.jsonl').unlink()
        self.assertIn('op-1 has no phase-start on record', self.run_step('finish')[2])
        self.assertEqual(self.record()['pending']['op'], 'op-1')

    def test_a_second_begin_of_the_same_operation_resumes(self):
        self.run_step('begin')
        code, result, err = self.run_step('begin')
        self.assertEqual(code, 0, err)
        self.assertTrue(result['resumed'])
        self.assertEqual(self.events(), ['snapper-home-created', 'begin', 'phase-start', 'resume-start'])
        self.run_step('finish')
        self.assertEqual(
            json.loads((self.state / 'targets/fake-snapshots.jsonl').read_text().splitlines()[-1])['pre'], 4
        )  # paired with the resume's pre

    def test_another_unfinished_operation_refuses(self):
        self.run_step('begin')
        second = capture(
            ROOT, {'mode': 'none', 'path': None, 'source': 'binding'}, self.tmp / 'user-state', 'op-2', load
        )
        code, _, err = self.run_step('begin', op='op-2', capture_dir=second['directory'])
        self.assertEqual(code, 1)
        self.assertIn('system operation op-1 is unfinished', err)
        with mock.patch.object(root_op, '_account_exists', return_value=True):
            code, _, err = self.run_step('begin', op='op-2', uid=4343, capture_dir=second['directory'])
        self.assertEqual(code, 1)
        self.assertIn('of another user, tester, is unfinished', err)
        # Nobody could ever finish or abandon it for an account that was removed.
        code, _, err = self.run_step('begin', op='op-2', uid=4343, capture_dir=second['directory'])
        self.assertEqual(code, 0, err)

    def test_a_changed_capture_is_refused(self):
        (self.capture / 'supplement/config.yaml').write_text('# changed after the capture\n')
        code, _, err = self.run_step('begin', sha=self.manifest_digest())
        self.assertEqual(code, 1)
        self.assertIn('does not match its manifest', err)
        self.assertFalse((self.state / 'targets/4242.json').exists())

    def manifest_digest(self):
        return hashlib.sha256((self.capture / 'manifest.json').read_bytes()).hexdigest()

    def test_a_manifest_other_than_the_wrappers_is_refused(self):
        code, _, err = self.run_step('begin', sha='0' * 64)
        self.assertEqual(code, 1)
        self.assertIn('does not match the digest the wrapper passed', err)

    def test_extra_files_and_links_are_refused(self):
        (self.capture / 'extra.txt').write_text('x\n')
        self.assertIn('other files than its manifest', self.run_step('begin')[2])
        (self.capture / 'extra.txt').unlink()
        (self.capture / 'link').symlink_to('/etc/hostname')
        self.assertIn('something other than a file', self.run_step('begin')[2])
        (self.capture / 'link').unlink()
        (self.capture / 'directory-link').symlink_to('/etc', target_is_directory=True)
        self.assertIn('a symbolic link: directory-link', self.run_step('begin')[2])
        (self.capture / 'directory-link').unlink()
        os.mkfifo(self.capture / 'fifo')  # checked after opening, never read
        self.assertIn('something other than a file', self.run_step('begin')[2])

    def test_an_override_named_like_the_manifest_is_an_ordinary_file(self):
        (self.supplement / 'overrides/niri.kdl').rename(self.supplement / 'overrides/manifest.json')
        config = self.supplement / 'config.yaml'
        config.write_text(config.read_text().replace('niri: overrides/niri.kdl', 'niri: overrides/manifest.json'))
        selection = {'mode': 'supplement', 'path': str(self.supplement), 'source': 'binding'}
        manifest = capture(ROOT, selection, self.tmp / 'user-state', 'op-5', load)
        from shaffy.capture import verify

        verify(manifest['directory'])
        code, _, err = self.run_step('begin', op='op-5', capture_dir=manifest['directory'])
        self.assertEqual(code, 0, err)

    def test_operation_ids_and_references_cannot_leave_their_directories(self):
        code, _, err = self.run_step('begin', op='../outside')
        self.assertEqual(code, 1)
        self.assertIn('is not an operation ID', err)
        self.assertFalse((self.tmp / 'outside').exists())
        settings = json.loads((self.capture / 'settings.json').read_text())
        manifest = json.loads((self.capture / 'manifest.json').read_text())
        for path, problem in {
            f'{self.capture}/../../../../etc/hostname': 'lies outside the capture',
            '/etc/hostname': 'lies outside the capture',
            f'{self.capture}/settings.json/../supplement/config.yaml': 'lies outside the capture',
            'supplement/config.yaml': 'lies outside the capture',
            f'{self.capture}/supplement/missing.kdl': 'is missing from the root copy',
            f'{self.capture}/supplement': 'is missing from the root copy',
        }.items():
            for place in ('overrides', 'references'):
                with self.subTest(path, place=place):
                    changed = json.loads(json.dumps(settings))
                    changed['shaffy'][place] = {'niri': path} if place == 'overrides' else [path]
                    (self.capture / 'settings.json').write_text(json.dumps(changed))
                    digest = hashlib.sha256((self.capture / 'settings.json').read_bytes()).hexdigest()
                    files = {**manifest['files'], 'settings.json': digest}
                    (self.capture / 'manifest.json').write_text(json.dumps({**manifest, 'files': files}))
                    code, _, err = self.run_step('begin')
                    self.assertEqual(code, 1)
                    self.assertIn(problem, err)
                    self.assertFalse((self.state / 'targets/4242.json').exists())

    def test_abandon_clears_root_pending_and_keeps_the_copy(self):
        self.run_step('begin')
        code, result, err = self.run_step('abandon')
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.record()['pending'])
        self.assertEqual(result['pre_snapshots'], [{'root': 1, 'home': 2}])
        self.assertTrue((self.state / 'ops/op-1/capture').is_dir())
        self.assertEqual(self.events()[-1], 'abandoned')
        self.assertIn('not the unfinished system operation', self.run_step('abandon')[2])

    def test_rebind_moves_the_root_binding_only_between_operations(self):
        self.run_step('begin')
        arguments = [
            'rebind',
            '--op',
            'op-2',
            '--uid',
            '4242',
            '--mode',
            'supplement',
            '--path',
            '/new',
            '--supplement-id',
            'synthetic-desktop',
            '--test-prerequisites',
            'fake',
            '--state-dir',
            str(self.state),
        ]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(root_op.main(arguments), 1)
        self.assertIn('is unfinished', err.getvalue())
        self.run_step('finish')
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(root_op.main(arguments), 0)
        self.assertEqual(self.record()['binding']['path'], '/new')

    def test_a_second_target_user_is_added_to_the_home_configuration(self):
        self.run_step('begin')
        self.run_step('finish')
        second = capture(
            ROOT, {'mode': 'none', 'path': None, 'source': 'binding'}, self.tmp / 'user-state', 'op-6', load
        )
        arguments = [
            'begin',
            '--op',
            'op-6',
            '--uid',
            '4343',
            '--user',
            'second',
            '--home',
            '/home/second',
            '--capture',
            second['directory'],
            '--manifest-sha256',
            hashlib.sha256((Path(second['directory']) / 'manifest.json').read_bytes()).hexdigest(),
            '--test-prerequisites',
            'fake',
            '--state-dir',
            str(self.state),
        ]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(root_op.main(arguments), 0)
        self.assertEqual((self.state / 'targets/fake-home-users').read_text().split(), ['tester', 'second'])
        self.assertIn('snapper-home-configured', self.events(4343))

    def test_a_different_binding_is_refused(self):
        self.run_step('begin')
        self.run_step('finish')
        other = capture(
            ROOT, {'mode': 'none', 'path': None, 'source': 'binding'}, self.tmp / 'user-state', 'op-3', load
        )
        code, _, err = self.run_step('begin', op='op-3', capture_dir=other['directory'])
        self.assertEqual(code, 1)
        self.assertIn('supplement rebind', err)

    def test_finish_without_the_operation_refuses(self):
        code, _, err = self.run_step('finish')
        self.assertEqual(code, 1)
        self.assertIn('not the unfinished system operation', err)

    def test_the_test_adapter_is_refused_outside_a_container(self):
        with mock.patch.object(root_op, '_in_container', return_value=False):
            code, _, err = self.run_step('begin')
        self.assertEqual(code, 1)
        self.assertIn('refused outside a container', err)

    def test_without_the_adapter_the_state_and_snapper_are_the_real_ones(self):
        built = []

        class Built(root_op.Operation):
            def __init__(self, args):
                super().__init__(args)
                built.append(self)

            def abandon(self):
                return {}

        for extra, refused in ((['--state-dir', '/x'], True), (['--test-fault', 'x'], True), ([], False)):
            with (
                mock.patch.object(root_op, 'Operation', Built),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(root_op.main(['abandon', '--op', 'op-1', '--uid', '4242', *extra]), int(refused))
            self.assertEqual('are for tests only' in err.getvalue(), refused)
        [operation] = built
        self.assertEqual((operation.state, type(operation.snapper)), (Path('/var/lib/shaffy'), root_op.Snapper))

    def test_the_root_files_are_private_except_what_the_user_side_reads(self):
        self.state.mkdir()
        self.state.chmod(0o700)
        before = os.umask(0o022)
        self.addCleanup(os.umask, before)
        self.assertEqual(self.run_step('begin')[0], 0)
        self.assertEqual(os.umask(0o022), 0o022)
        modes = {}
        for path in (self.state, *self.state.rglob('*')):
            modes.setdefault(oct(stat.S_IMODE(path.stat().st_mode)), []).append(str(path.relative_to(self.state)))
        self.assertEqual(modes.pop('0o755'), ['.', 'targets'])
        self.assertEqual(sorted(modes.pop('0o644')), ['targets/4242.journal.jsonl', 'targets/4242.json'])
        self.assertLessEqual({'lock', 'ops/op-1/settings.play.json'}, set(modes['0o600']))
        self.assertLessEqual({'ops', 'ops/op-1', 'ops/op-1/capture/supplement'}, set(modes['0o700']))
        self.assertEqual(sorted(modes), ['0o600', '0o700'])

    def test_a_record_is_on_the_disk_before_it_gets_its_name(self):
        path = self.tmp / 'record.json'
        with disk_order() as order:
            root_op.write_json(path, {'op': 'op-1'}, 0o644)
        self.assertEqual(order, [('sync', path.read_text()), ('rename', 'record.json'), ('sync', self.tmp)])
        before = sorted(self.tmp.iterdir())
        with self.assertRaises(TypeError):
            root_op.write_json(path, {'op': object()}, 0o644)
        self.assertEqual((json.loads(path.read_text()), sorted(self.tmp.iterdir())), ({'op': 'op-1'}, before))
        self.run_step('begin')
        with disk_order() as order:
            self.run_step('abandon')
        journal = (self.state / 'targets/4242.journal.jsonl').read_text()
        record = (self.state / 'targets/4242.json').read_text()
        self.assertEqual(order[:2], [('sync', journal), ('sync', record)])  # the journal keeps the copy from pruning

    def test_a_second_step_is_refused_while_one_runs(self):
        self.run_step('begin')
        with open(self.state / 'lock') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            code, _, err = self.run_step('finish')
        self.assertEqual(code, 1)
        self.assertIn('another Shaffy OS system step is running', err)
        self.assertEqual(self.record()['pending']['op'], 'op-1')

    def test_finish_reads_its_own_events_past_a_torn_line(self):
        self.run_step('begin')
        journal = self.state / 'targets/4242.journal.jsonl'
        own = journal.read_text()
        other = json.dumps({'op': 'op-0', 'event': 'phase-start', 'pre': {'root': 98, 'home': 99}})
        journal.write_text(f'{{"op": "op-1", "ev\n[]\n{own}{other}\n{{"torn')
        self.assertEqual(self.run_step('finish')[0], 0)
        log = [json.loads(line) for line in (self.state / 'targets/fake-snapshots.jsonl').read_text().splitlines()]
        self.assertEqual([entry['pre'] for entry in log if entry['type'] == 'post'], [1, 2])
        last = [json.loads(line)['event'] for line in journal.read_text().splitlines()[-2:]]
        self.assertEqual(last, ['phase-done', 'complete'])  # the torn line did not swallow the next event

    def test_a_resume_uses_the_copy_that_begin_verified(self):
        self.run_step('begin')
        sha = hashlib.sha256((self.capture / 'manifest.json').read_bytes()).hexdigest()
        (self.capture / 'supplement/config.yaml').write_text('schema_version: 1\n')
        code, result, err = self.run_step('begin', sha=sha)
        self.assertEqual((code, err), (0, ''))
        self.assertTrue(result['resumed'])

    def test_a_next_operation_keeps_what_the_record_holds(self):
        self.run_step('begin')
        self.run_step('finish')
        self.assertEqual(self.run_step('begin', op='op-2')[0], 0)
        record = self.record()
        self.assertEqual((record['last_completed_op'], record['pending']['op']), ('op-1', 'op-2'))
        self.assertEqual(record['phases']['system']['op'], 'op-1')

    def test_a_record_that_is_not_this_targets_or_from_another_release_is_refused(self):
        self.run_step('begin')
        self.run_step('finish')
        path, record = self.state / 'targets/4242.json', self.record()
        for change, message in (
            ({'target': {**record['target'], 'home': '/home/second'}}, 'the root record names'),
            ({'target': {**record['target'], 'uid': 1}}, 'the root record names'),
            ({'record_version': 2}, 'unknown record_version'),
            ({'pending': {'scope': 'system'}}, "it has no 'op'"),
        ):
            with self.subTest(change=change):
                path.write_text(json.dumps(record | change))
                code, _, err = self.run_step('begin', op='op-2')
                self.assertEqual(code, 1)
                self.assertIn(message, err)

    def test_a_machine_that_cannot_take_snapshots_is_refused_before_any_is_taken(self):
        with mock.patch.object(root_op.FakeSnapper, 'problems', return_value=['no root configuration', 'no Btrfs']):
            code, _, err = self.run_step('begin')
        self.assertEqual(code, 1)
        self.assertIn('no root configuration; no Btrfs', err)
        self.assertEqual(list((self.state / 'targets').iterdir()), [])


class SnapperTests(unittest.TestCase):
    """The commands for the real Snapper: a mistake here shows only in a system apply on a real machine."""

    RIGHT = root_op.HOME_CONFIG | {'ALLOW_USERS': 'other tester'}

    def commands(self, action, *arguments, configs=('root', 'home'), values=(), fstype='btrfs', status=0):
        """What ACTION returns, and the snapper commands it ran."""
        ran = []

        def run(command, **_):
            if command[0] == 'findmnt':
                return subprocess.CompletedProcess(command, 0, fstype if command[-1] == '/home' else 'btrfs\n', '')
            ran.append(command)
            return subprocess.CompletedProcess(command, status, '17\n', 'no space\n')

        with (
            mock.patch.object(subprocess, 'run', run),
            mock.patch('os.path.exists', lambda path: path in [f'/etc/snapper/configs/{name}' for name in configs]),
            mock.patch.object(root_op, '_config_values', return_value=dict(values)),
        ):
            return getattr(root_op.Snapper(None), action)(*arguments), ran

    def test_it_needs_btrfs_and_a_root_configuration(self):
        self.assertEqual(self.commands('problems')[0], [])
        self.assertEqual(self.commands('problems', configs=())[0], ['snapper has no root configuration'])
        for fstype, found in (('ext4\n', 'ext4'), ('', 'nothing')):
            expected = [f'/home is not a Btrfs subvolume (found {found})']
            self.assertEqual(self.commands('problems', fstype=fstype)[0], expected)

    def test_the_home_configuration_is_made_once_and_only_what_drifted_is_set(self):
        done, ran = self.commands('ensure_home', 'tester', configs=('root',))
        self.assertEqual((done, ran[0]), ('created', ['snapper', '-c', 'home', 'create-config', '/home']))
        settings = {f'{key}={value}' for key, value in root_op.HOME_CONFIG.items()} | {'ALLOW_USERS=tester'}
        self.assertEqual((ran[1][:4], set(ran[1][4:])), (['snapper', '-c', 'home', 'set-config'], settings))
        self.assertEqual(self.commands('ensure_home', 'tester', values=self.RIGHT), (None, []))
        for drifted, wanted in (
            ({'NUMBER_LIMIT': '50'}, 'NUMBER_LIMIT=10'),
            ({'ALLOW_USERS': 'other'}, 'ALLOW_USERS=other tester'),
        ):
            found = self.commands('ensure_home', 'tester', values=self.RIGHT | drifted)
            self.assertEqual(found, ('configured', [['snapper', '-c', 'home', 'set-config', wanted]]))

    def test_a_snapshot_is_paired_numbered_and_named(self):
        number, [command] = self.commands('snapshot', 'home', 'pre', 'shaffy op-1 system')
        self.assertEqual(number, 17)
        self.assertEqual(command[:5], ['snapper', '-c', 'home', 'create', '--type'])
        self.assertEqual((command[5], command[-2:]), ('pre', ['--description', 'shaffy op-1 system']))
        _, [command] = self.commands('snapshot', 'home', 'post', 'shaffy op-1 system', 17)
        self.assertEqual(command[-2:], ['--pre-number', '17'])
        with self.assertRaisesRegex(root_op.RootError, 'snapper -c home create failed: no space'):
            self.commands('snapshot', 'home', 'pre', 'x', status=1)

    def test_a_configuration_file_is_read_as_snapper_writes_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'home'
            path.write_text('# users\nALLOW_USERS="one two"\n\nSYNC_ACL="yes"\nbroken\n')
            self.assertEqual(root_op._config_values(path), {'ALLOW_USERS': 'one two', 'SYNC_ACL': 'yes'})

    def test_a_container_is_known_by_the_file_its_engine_makes(self):
        for present, expected in (('/.dockerenv', True), ('/run/.containerenv', True), ('/etc/passwd', False)):
            with mock.patch.object(Path, 'exists', lambda path, present=present: str(path) == present):
                self.assertIs(root_op._in_container(), expected)


class AgreementTests(unittest.TestCase):
    USER = {
        'target': {'uid': 1000, 'user': 'u', 'home': '/home/u'},
        'binding': {'mode': 'supplement', 'path': '/s', 'supplement_id': 'id'},
        'pending': None,
    }

    def test_equal_records_agree_and_every_compared_field_counts(self):
        root = copy.deepcopy(self.USER)
        self.assertEqual(disagreements(self.USER, root), [])
        for path, value in (
            (('target', 'uid'), 1001),
            (('target', 'home'), '/x'),
            (('binding', 'mode'), 'none'),
            (('binding', 'path'), '/t'),
            (('binding', 'supplement_id'), 'other'),
        ):
            changed = copy.deepcopy(root)
            changed[path[0]][path[1]] = value
            with self.subTest(field='.'.join(path)):
                self.assertEqual(len(disagreements(self.USER, changed)), 1)

    def test_system_operations_must_match_and_home_ones_do_not_count(self):
        user = dict(self.USER, pending={'op': 'a', 'scope': 'home'})
        self.assertEqual(disagreements(user, dict(self.USER, pending=None)), [])
        user = dict(self.USER, pending={'op': 'a', 'scope': 'system'})
        self.assertEqual(disagreements(user, dict(self.USER, pending={'op': 'a'})), [])
        self.assertTrue(disagreements(user, dict(self.USER, pending=None)))
        self.assertTrue(disagreements(self.USER, dict(self.USER, pending={'op': 'b'})))


class WrapperTests(unittest.TestCase):
    """The wrapper's decisions from the user and root records, without running a play."""

    def setUp(self):
        from shaffy import system
        from shaffy.records import Records, new_record
        from shaffy.source import manifest

        self.system = system
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        tmp = Path(self.temporary.name)
        self.root_state = tmp / 'root'
        (self.root_state / 'targets').mkdir(parents=True)
        environment = mock.patch.dict(
            os.environ,
            {
                'HOME': str(tmp / 'home'),
                'XDG_STATE_HOME': str(tmp / 'home/.local/state'),
                'SHAFFY_TEST_PREREQUISITES': 'fake',
                'SHAFFY_TEST_ROOT_STATE': str(self.root_state),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        container = mock.patch.object(system, '_in_container', return_value=True)
        container.start()
        self.addCleanup(container.stop)
        self.records = Records()
        record = new_record({'mode': 'none', 'path': None, 'supplement_id': None}, ROOT)
        self.uid = record['target']['uid']
        self.user = record
        self.source = manifest(ROOT)

    def pending(self, op='op-9'):
        self.user['pending'] = {
            'op': op,
            'scope': 'system',
            'capture': '/nonexistent',
            'phase': 'system',
            'started_at': 'x',
            'checkout': str(ROOT),
            'settings_sha256': 'x',
            'source': self.source,
        }
        self.records.write(self.user)

    def root(self, **fields):
        record = {
            'record_version': 1,
            'target': self.user['target'],
            'binding': self.user['binding'],
            'pending': None,
            'last_completed_op': None,
            'phases': {},
            **fields,
        }
        (self.root_state / f'targets/{self.uid}.json').write_text(json.dumps(record))

    def root_journal(self, *events, op='op-9'):
        with open(self.root_state / f'targets/{self.uid}.journal.jsonl', 'a') as journal:
            for event in events:
                journal.write(json.dumps({'at': 'x', 'op': op, 'event': event}) + '\n')

    def resume(self):
        messages = []
        return self.system.SystemApply(ROOT, out=messages.append).resume(), messages

    def test_an_operation_root_never_took_is_cleared(self):
        self.pending()
        code, messages = self.resume()
        self.assertEqual(code, 0)
        self.assertIsNone(self.records.read()['pending'])
        self.assertIn('had not reached root', messages[0])

    def test_an_operation_root_completed_is_completed_for_the_user(self):
        self.pending()
        self.root_journal('begin', 'phase-start', 'phase-done', 'complete')
        self.root(last_completed_op='op-9')
        code, _ = self.resume()
        self.assertEqual(code, 0)
        record = self.records.read()
        self.assertIsNone(record['pending'])
        self.assertTrue(record['system']['bound'])
        self.assertEqual(record['last_completed_op'], 'op-9')

    def test_an_operation_root_does_not_hold_is_cleared_even_with_a_journal_line(self):
        # Root writes its record before its journal, so a `begin` line without root pending means
        # root took nothing that needs finishing.
        self.pending()
        self.root_journal('begin')
        self.root(pending={'op': 'op-other'})
        code, _ = self.resume()
        self.assertEqual(code, 0)
        self.assertIsNone(self.records.read()['pending'])

    def test_a_record_for_another_target_is_not_resumed(self):
        from shaffy.records import RecordError

        self.user['target'] = {**self.user['target'], 'uid': self.uid + 1, 'home': '/home/second'}
        self.pending()
        with self.assertRaisesRegex(RecordError, 'is bound for'):
            self.resume()
        self.assertIsNotNone(self.records.read()['pending'])

    def test_a_started_operation_root_no_longer_holds_refuses(self):
        self.pending()
        self.root_journal('begin', 'phase-start')
        self.root()
        with self.assertRaisesRegex(self.system.ApplyError, 'replaced or removed.*apply --abandon'):
            self.resume()

    def test_abandoning_an_operation_root_never_took_clears_the_user_side(self):
        self.pending()
        messages = []
        self.assertEqual(self.system.SystemApply(ROOT, out=messages.append).abandon(), 0)
        self.assertIsNone(self.records.read()['pending'])
        self.assertIn('nothing was deleted', messages[-1])

    def test_abandoning_what_root_completed_completes_it(self):
        self.pending()
        self.root(last_completed_op='op-9')
        self.assertEqual(self.system.SystemApply(ROOT, out=lambda _: None).abandon(), 0)
        record = self.records.read()
        self.assertTrue(record['system']['bound'])
        self.assertEqual(record['last_completed_op'], 'op-9')

    def test_a_root_operation_is_abandoned_without_a_user_record(self):
        self.root(pending={'op': 'op-root'})
        plays = []
        with (
            mock.patch.object(self.system.bootstrap, 'problems', return_value=[]),
            mock.patch.object(
                self.system.SystemApply,
                '_run_play',
                side_effect=lambda playbook, operation, tags=None: plays.append((playbook, operation)) or 0,
            ),
        ):
            self.assertEqual(self.system.SystemApply(ROOT, out=lambda _: None).abandon(), 0)
        self.assertEqual(plays[0][0], 'records.yml')
        self.assertEqual((plays[0][1]['op'], plays[0][1]['action']), ('op-root', 'abandon'))
        self.assertIsNone(self.records.read())

    def test_a_changed_supplement_id_refuses_before_anything_is_written(self):
        supplement = Path(self.temporary.name) / 'supplement'
        shutil.copytree(FIXTURE, supplement)
        self.user['binding'] = {'mode': 'supplement', 'path': str(supplement), 'supplement_id': 'synthetic-desktop'}
        self.records.write(self.user)
        config = supplement / 'config.yaml'
        config.write_text(config.read_text().replace('supplement_id: synthetic-desktop', 'supplement_id: renamed'))
        with (
            mock.patch.object(self.system.bootstrap, 'problems', return_value=[]),
            self.assertRaisesRegex(self.system.ApplyError, 'rebind --path .* --new-id'),
        ):
            self.system.SystemApply(ROOT, out=lambda _: None).start('op-10')
        self.assertIsNone(self.records.read()['pending'])
        self.assertFalse(list((Path(self.temporary.name) / 'home/.local/state/shaffy/runs').glob('*')))

    def test_a_home_apply_after_an_unfinished_first_system_operation_names_that_operation(self):
        from shaffy.apply import ApplyError, HomeApply

        self.pending()  # the root record exists, but the user record is not marked bound yet
        self.root(pending={'op': 'op-9'})
        with self.assertRaisesRegex(ApplyError, 'operation op-9 is unfinished; run ./bin/shaffy apply --resume'):
            HomeApply(ROOT, None, lambda _: None).start('op-10')

    def test_an_unknown_root_record_names_the_adoption(self):
        self.records.write(self.user)
        self.root()
        with self.assertRaisesRegex(self.system.ApplyError, 'attach --adopt-system-record'):
            self.system.SystemApply(ROOT, out=lambda _: None).start('op-10')

    def test_disagreeing_records_refuse(self):
        self.user['system']['bound'] = True
        self.records.write(self.user)
        self.root(binding={'mode': 'supplement', 'path': '/elsewhere', 'supplement_id': 'x'})
        with self.assertRaisesRegex(self.system.RecordError, 'records disagree'):
            self.system.SystemApply(ROOT, out=lambda _: None).start('op-10')

    def test_the_test_adapter_is_refused_outside_a_container(self):
        with (
            mock.patch.object(self.system, '_in_container', return_value=False),
            self.assertRaisesRegex(self.system.ApplyError, 'outside a container'),
        ):
            self.system.SystemApply(ROOT)


if __name__ == '__main__':
    unittest.main()
