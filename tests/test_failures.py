"""A command that fails names the real cause and the next command, and never ends in a traceback.

tests/test_recovery.py fails every command at each of its changes; these are the failures it does not reach.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from recovery import ROOT, USERS, named, way_out
from shaffy import snapshots, validate_home
from shaffy.apply import ApplyError
from test_recovery import RecoveryTests


def without(data, dotted):
    """DATA without the key DOTTED names."""
    *parents, last = dotted.split('.')
    inner = data
    for name in parents:
        inner = inner[name]
    del inner[last]
    return data


class DamagedRecordTests(RecoveryTests):
    """A record that is JSON but not a record, or lacks a part, is named with the way to replace it."""

    def damaged(self, path, *keys, check):
        """Damage PATH in each way, KEYS missing among them, and run CHECK."""
        whole = path.read_text()
        for name, text in {
            'cut in half': whole[: len(whole) // 2],
            'a list': '[]',
            'null': 'null',
            'empty': '',
            **{f'no {key}': json.dumps(without(json.loads(whole), key)) for key in keys},
        }.items():
            with self.subTest(name):
                held = self.machine.save()
                path.write_text(text)
                try:
                    check()
                finally:
                    self.machine.restore(held)

    def move_aside(self, path, output):
        """The refusal names the exact command that moves the file aside; do what it does."""
        self.assertIn(f'mv {path} {path}.damaged', output)
        path.rename(f'{path}.damaged')

    def test_the_user_record(self):
        self.applied()
        path = self.machine.state('ada') / 'binding.json'

        def check():
            for command in (['status', '--no-drift'], ['apply'], ['apply', '--system'], ['apply', '--resume']):
                self.assertIn(str(path), self.shaffy(*command, code=1))
            self.move_aside(path, self.shaffy('apply', code=1))
            way_out(self.machine, 'ada')

        self.damaged(path, 'target', 'target.home', 'binding.path', 'checkout', 'system', 'pending', check=check)

    def test_the_user_record_of_an_unfinished_operation(self):
        self.attach()
        self.shaffy('apply', fail='validate', code=1)
        path = self.machine.state('ada') / 'binding.json'

        def check():
            self.move_aside(path, self.shaffy('apply', '--resume', code=1))
            way_out(self.machine, 'ada')

        self.damaged(path, 'pending.op', 'pending.capture', 'pending.source', check=check)

    def test_the_root_record(self):
        self.applied()
        path = self.machine.root / f'shaffy/targets/{USERS["ada"]}.json'

        def check():
            for command in (['status', '--no-drift'], ['apply'], ['apply', '--system']):
                self.assertIn(str(path), self.shaffy(*command, code=1))
            self.move_aside(path, self.shaffy('apply', '--system', code=1))
            way_out(self.machine, 'ada')

        self.damaged(path, 'target', 'binding.mode', 'pending', 'last_completed_op', check=check)

    def test_the_root_record_of_another_user(self):
        self.applied('bob')
        self.attach()
        path = self.machine.root / f'shaffy/targets/{USERS["bob"]}.json'

        def check():
            self.move_aside(path, self.shaffy('apply', '--system', code=1))
            self.assertIn('--resume', named(self.shaffy('status', '--no-drift'))[0])
            self.shaffy('apply', '--resume')

        self.damaged(path, 'target', 'pending', check=check)

    def test_the_ledger(self):
        self.attach()
        self.machine.set('ada', integration='managed')
        self.shaffy('apply')
        path = self.machine.state('ada') / 'ledger.json'

        def check():
            self.assertIn(str(path), self.shaffy('status', '--no-drift'))
            self.move_aside(path, self.shaffy('apply', code=1))
            way_out(self.machine, 'ada')

        self.damaged(path, 'integrations', 'integrations.demo.state', 'integrations.demo.activation', check=check)

    def test_an_abandon_with_a_damaged_ledger_still_ends_the_operation(self):
        self.attach()
        self.shaffy('apply', fail='validate', code=1)
        (self.machine.state('ada') / 'ledger.json').write_text('{')
        self.assertIn('is abandoned', self.shaffy('apply', '--abandon'))
        self.assertEqual(self.machine.pending('ada'), (None, None))


class SnapshotTests(RecoveryTests):
    def test_a_home_apply_without_its_first_snapshot_leaves_nothing_unfinished(self):
        self.attach()
        output = self.shaffy('apply', fail='pre', code=1)
        self.assertIn('no space left on device', output)
        self.assertIn('nothing was changed', output)
        self.assertEqual(self.machine.pending('ada'), (None, None))
        self.shaffy('apply')

    def test_a_resume_without_its_first_snapshot_changes_nothing(self):
        self.attach()
        self.shaffy('apply', fail='validate', code=1)
        output = self.shaffy('apply', '--resume', fail='pre', code=1)
        self.assertIn('no space left on device', output)
        self.assertEqual(named(output), [('apply', '--resume'), ('apply', '--abandon')])
        self.assertEqual(self.machine.events('ada')[-1]['event'], 'resume-refused')
        self.shaffy('apply', '--resume')

    def test_a_home_apply_without_its_last_snapshot_is_resumed(self):
        self.attach()
        output = self.shaffy('apply', fail='post', code=1)
        self.assertIn('no space left on device', output)
        self.assertEqual(named(output), [('apply', '--resume'), ('apply', '--abandon')])
        self.shaffy('apply', '--resume')


class HomePairTests(unittest.TestCase):
    """The snapshots around a command such as the Zotero profile move."""

    def pair(self, fail, command):
        class Snapper:
            def problems(self):
                return []

            def snapshot(self, kind, description, pre=None):
                if kind == fail:
                    raise ApplyError(f'snapper could not create the {kind} snapshot: no space left on device')
                return 7

        said = io.StringIO()
        with (
            mock.patch.object(snapshots, 'adapter', lambda state: Snapper()),
            contextlib.redirect_stderr(said),
            snapshots.home_pair('a move'),
        ):
            command()
        return said.getvalue()

    def test_the_commands_own_error_survives_a_failing_snapshot(self):
        def command():
            raise PermissionError('the profile is not yours')

        with self.assertRaisesRegex(PermissionError, 'the profile is not yours'):
            self.pair('post', command)

    def test_a_command_that_succeeded_stays_a_success(self):
        said = self.pair('post', lambda: None)
        self.assertIn('no space left on device', said)
        self.assertIn('pre snapshot 7', said)

    def test_nothing_runs_without_the_first_snapshot(self):
        with self.assertRaisesRegex(snapshots.SnapshotError, 'nothing was changed'):
            self.pair('pre', lambda: self.fail('it ran'))


class ProgramTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def test_a_validator_that_hangs_or_is_missing_is_a_problem_with_a_name(self):
        config = self.folder / '.config/niri/config.kdl'
        config.parent.mkdir(parents=True)
        config.touch()
        late = subprocess.TimeoutExpired(['niri'], 60)
        for error, said in ((late, '60 seconds'), (FileNotFoundError(2, 'No such file or directory'), 'No such file')):
            with self.subTest(said), mock.patch.object(validate_home.subprocess, 'run', side_effect=error):
                (problem,) = validate_home.validate_desktop(self.folder)
                self.assertRegex(problem, f'^niri: .*{said}')

    def test_only_a_setting_that_a_plugin_s_widget_dropped_stops_no_apply(self):
        folder = self.folder / '.config/noctalia'
        folder.mkdir(parents=True)
        (folder / '95-apps.toml').write_text('[widget.timer]\ntype = "noctalia/timer:bar"\nold = 1\n')
        (folder / '97-own.toml').write_text('[widget.clock]\ntype = "clock"\nold = 1\n')
        for warning, stops in {
            'widget.timer.old: unknown setting': False,
            'widget.clock.old: unknown setting': True,
            'bar.main.old: unknown setting': True,
            'plugin_settings.noctalia/timer.old: unknown setting': True,
            'widget.timer.mode: "old" is not one of the allowed values': True,
        }.items():
            said = f'WARN  {folder}/95-apps.toml:3:7: {warning}\n\n✓ Config is valid (1 warning(s))\n'
            done = subprocess.CompletedProcess([], 0, said, '')
            with self.subTest(warning), mock.patch.object(validate_home.subprocess, 'run', return_value=done):
                self.assertEqual(bool(validate_home.validate_desktop(self.folder)), stops)

    def test_ctrl_c_during_the_system_play_waits_for_ansible_to_end(self):
        """The terminal sends Ctrl-C to both; Ansible needs a moment to stop its tasks and report."""
        play = self.folder / 'play'
        play.write_text(
            '#!/bin/sh\ntrap "sleep 1; touch ended; exit 99" INT\ntouch started\nwhile :; do sleep 0.1; done\n'
        )
        play.chmod(0o755)
        program = f"""
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, {str(ROOT / 'lib')!r})
from shaffy import system
with mock.patch.object(system.bootstrap, 'ansible_command', lambda *_: ([{str(play)!r}], {{}})):
    wrapper = SimpleNamespace(checkout=Path({str(self.folder)!r}), fake=True, _environment=lambda operation: {{}})
    sys.exit(system.SystemApply._run_play(wrapper, 'site.yml', {{}}))
"""
        child = subprocess.Popen([sys.executable, '-c', program], start_new_session=True, stderr=subprocess.DEVNULL)
        for _ in range(200):
            if (self.folder / 'started').exists():
                break
            time.sleep(0.05)
        os.killpg(child.pid, signal.SIGINT)
        self.assertEqual(child.wait(20), 99)
        self.assertTrue((self.folder / 'ended').exists())


if __name__ == '__main__':
    unittest.main()
