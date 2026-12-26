"""Every state an interrupted operation can leave has a command that leads out of it, and names it.

The machine is tests/recovery.py's: real commands, records and root steps on two folders for `/` and `/home`.
`way_out` types only what the refusals and `status` name, until both applies succeed.
"""

import re
import shutil
import tempfile
import unittest

from recovery import ROOT, USERS, Machine, named, way_out

# The first words of each row of the Recovery table, and its test.
ROWS = {
    'Home operation unfinished, no `phase-start`': 'a_home_operation_before_its_phase_start_is_cleared',
    'Home operation with `phase-start`': 'a_home_operation_that_started_is_resumed_as_often_as_it_takes',
    'Home operation whose `phase-done`': 'a_home_operation_whose_end_is_journaled_is_recorded',
    'Home operation without a readable `begin`': 'a_home_operation_with_a_damaged_capture_or_journal_is_abandoned',
    'System operation that root never took': 'a_system_operation_root_never_took_is_cleared',
    'System operation that root holds': 'a_system_operation_root_holds_is_resumed_or_abandoned',
    'Root finished, user side unfinished': 'a_system_operation_root_completed_is_completed_by_either_command',
    'Root abandoned the operation': 'a_system_operation_root_ended_is_cleared',
    'The root journal shows the operation started': 'a_system_operation_whose_root_record_was_removed_is_abandoned',
    'Root holds an operation the user record does not': 'an_operation_only_root_holds_is_abandoned',
    'The system is bound, but there is no root record': 'a_missing_root_record_is_written_again',
    'A root record the user record does not know': 'an_unknown_root_record_is_adopted',
    'The two records name another binding': 'records_with_another_binding_are_moved_together',
    'An integration left changing': 'an_integration_left_changing_is_adopted_or_released',
}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.machine = Machine(temporary.name)

    def shaffy(self, *arguments, user='ada', code=0, **options):
        found = self.machine.do(user, *arguments, **options)
        self.assertEqual(found.code, code, found.output)
        return found.output

    def attach(self, user='ada'):
        self.shaffy('supplement', 'attach', '--supplement', str(self.machine.supplement(user)), user=user)

    def applied(self, user='ada'):
        """An installation whose home and system are applied."""
        self.attach(user)
        self.shaffy('apply', user=user)
        self.shaffy('apply', '--system', user=user)

    def stop_at(self, reached, *arguments, user='ada'):
        """Run a command and cut it at its first change after which `reached` holds."""
        held = self.machine.save()
        for stop in range(1, 200):
            self.machine.restore(held)
            if self.machine.do(user, *arguments, stop=stop).code is not None:
                self.fail('the command ended before that')
            if reached():
                return
        self.fail('not reached')

    def happened(self, *events, root=False, user='ada'):
        """Whether the newest events of the journal are these."""
        return lambda: [e['event'] for e in self.machine.events(user, root)][-len(events) :] == list(events)

    def status(self, user='ada'):
        return re.sub(r'\s+', ' ', self.shaffy('status', '--no-drift', user=user))

    def assert_named(self, *command, user='ada'):
        """`status` names the command, and it is the first a person would try."""
        self.assertEqual(named(self.status(user))[0], command)
        way_out(self.machine, user)


class RecoveryTableTests(RecoveryTests):
    """Each row of the Recovery table in docs/ARCHITECTURE.md, in its order."""

    def test_a_home_operation_before_its_phase_start_is_cleared(self):
        self.attach()
        self.stop_at(lambda: self.machine.pending('ada')[0], 'apply')
        self.assertIn('Nothing was written yet', self.status())
        held = self.machine.save()
        self.assertIn('had written nothing', self.shaffy('apply', '--resume'))
        self.machine.restore(held)
        self.assert_named('apply', '--resume')

    def test_a_home_operation_that_started_is_resumed_as_often_as_it_takes(self):
        self.applied()
        self.machine.set('ada', value='two', integration='managed')
        self.stop_at(self.happened('phase-start'), 'apply')
        self.assertIn('may be partly written', self.status())
        for _ in range(2):
            self.stop_at(self.happened('resume-start'), 'apply', '--resume')
        self.shaffy('apply', '--resume')
        op = self.machine.record('ada')['last_completed_op']
        copies = [path.name for path in (self.machine.state('ada') / f'runs/{op}').glob('before*')]
        self.assertEqual(sorted(copies), ['before', 'before-resume-1', 'before-resume-2'])
        way_out(self.machine, 'ada')

    def test_a_home_operation_whose_end_is_journaled_is_recorded(self):
        self.attach()
        self.stop_at(self.happened('phase-done'), 'apply')
        self.assertIn('its completion is now recorded', self.shaffy('apply', '--resume'))
        way_out(self.machine, 'ada')

    def test_a_home_operation_with_a_damaged_capture_or_journal_is_abandoned(self):
        self.applied()
        self.machine.set('ada', value='two', integration='managed')
        self.stop_at(self.happened('phase-start'), 'apply')
        journal = self.machine.state('ada') / 'journal.jsonl'
        op = self.machine.pending('ada')[0]
        started = self.machine.save()
        lines = journal.read_text().splitlines(keepends=True)
        for damage in (
            lambda: shutil.rmtree(self.machine.state('ada') / f'runs/{op}/capture'),
            lambda: journal.write_text(''.join(lines) + f'{{"op": "{op}", "ev'),
            lambda: journal.write_text(''.join(line for line in lines if op not in line or '"begin"' not in line)),
        ):
            with self.subTest():
                self.machine.restore(started)
                damage()
                self.assertIn('apply --abandon', self.shaffy('apply', '--resume', code=1))
                way_out(self.machine, 'ada')

    def test_a_system_operation_root_never_took_is_cleared(self):
        self.attach()
        self.stop_at(lambda: self.machine.pending('ada')[0], 'apply', '--system')
        self.assertIn('Root has not taken it', self.status())
        self.assertIn('had not reached root', self.shaffy('apply', '--resume'))
        way_out(self.machine, 'ada')

    def test_a_system_operation_root_holds_is_resumed_or_abandoned(self):
        self.applied()
        self.machine.set('ada', value='two')
        self.shaffy('apply', '--system', fail='role', code=1)
        self.assertEqual(*self.machine.pending('ada'))
        failed = self.machine.save()
        self.stop_at(self.happened('resume-start', root=True), 'apply', '--resume')
        self.assert_named('apply', '--resume')
        self.machine.restore(failed)
        self.assertIn('nothing was deleted', self.shaffy('apply', '--abandon'))
        way_out(self.machine, 'ada')

    def test_a_system_operation_root_completed_is_completed_by_either_command(self):
        self.attach()
        self.stop_at(self.happened('complete', root=True), 'apply', '--system')
        self.assertIn('Root has completed it', self.status())
        held = self.machine.save()
        for command in ('--resume', '--abandon'):
            self.machine.restore(held)
            self.shaffy('apply', command)
            self.assertTrue(self.machine.record('ada')['system']['bound'])
            way_out(self.machine, 'ada')

    def test_a_system_operation_root_ended_is_cleared(self):
        def interrupted_abandon():
            self.shaffy('apply', '--system', fail='role', code=1)
            self.stop_at(lambda: self.machine.pending('ada')[1] is None, 'apply', '--abandon')

        def restored_home():
            self.shaffy('apply', '--system')  # its pre snapshot of /home holds the unfinished user record
            before = self.machine.snapshots('home')[-2]
            self.shaffy('apply', '--system')
            self.machine.roll_back(before)

        self.applied()
        held = self.machine.save()
        for reach in (interrupted_abandon, restored_home):
            with self.subTest(reach.__name__):
                self.machine.restore(held)
                reach()
                self.assertIsNotNone(self.machine.pending('ada')[0])
                self.assertIn('Root is done with it', self.status())
                self.assert_named('apply', '--resume')

    def test_a_system_operation_whose_root_record_was_removed_is_abandoned(self):
        self.applied()
        self.shaffy('apply', '--system', fail='role', code=1)
        next((self.machine.root / 'shaffy/targets').glob('*.json')).unlink()
        self.assertIn('replaced or removed', self.shaffy('apply', '--resume', code=1))
        self.assert_named('apply', '--abandon')

    def test_an_operation_only_root_holds_is_abandoned(self):
        self.applied()
        self.machine.roll_back(self.machine.snapshots('root')[-2])
        self.assertEqual(self.machine.pending('ada')[0], None)
        self.assertIsNotNone(self.machine.pending('ada')[1])
        self.assertIn('apply --system --abandon', self.shaffy('apply', code=1))
        self.assert_named('apply', '--system', '--abandon')

    def test_a_missing_root_record_is_written_again(self):
        self.applied()
        self.machine.roll_back(self.machine.snapshots('root')[0])
        self.assertIsNone(self.machine.root_record('ada'))
        self.assertIn('apply --system', self.shaffy('apply', code=1))
        self.assert_named('apply', '--system')

    def test_an_unknown_root_record_is_adopted(self):
        self.attach()
        self.shaffy('apply')
        self.shaffy('apply', '--system')
        self.machine.roll_back(self.machine.snapshots('home')[0])  # from the first home apply, still unfinished in it
        self.shaffy('apply', '--resume')
        self.assertFalse(self.machine.record('ada')['system']['bound'])
        self.assert_named('supplement', 'attach', '--supplement', '{supplement}', '--adopt-system-record')

    def test_records_with_another_binding_are_moved_together(self):
        self.applied()
        self.machine.move_supplement('ada')
        path = str(self.machine.supplement('ada'))
        self.stop_at(self.happened('rebind', root=True), 'supplement', 'rebind', '--path', path)
        self.assertIn('supplement rebind --path', self.shaffy('apply', code=1))
        self.assert_named('supplement', 'rebind', '--path', '{supplement}')

    def test_an_integration_left_changing_is_adopted_or_released(self):
        self.applied()
        self.machine.set('ada', integration='managed')
        self.shaffy('apply', fail='validate', code=1)
        self.shaffy('apply', '--abandon')
        self.assertIn('Left by an abandoned operation', self.status())
        held = self.machine.save()
        for action in ('adopt', 'release'):
            self.machine.restore(held)
            self.shaffy('integration', 'demo', action)
            way_out(self.machine, 'ada')

    def test_each_row_has_a_test_here(self):
        section = (ROOT / 'docs/ARCHITECTURE.md').read_text().split('\n## Recovery\n')[1].split('\n## ')[0]
        rows = [line[2:] for line in section.splitlines() if line.startswith('| ')][2:]
        self.assertEqual(len(rows), len(ROWS))
        for row, (words, test) in zip(rows, ROWS.items(), strict=True):
            self.assertTrue(row.startswith(words), f'{words!r} is not {row[:60]!r}')
            self.assertTrue(hasattr(self, f'test_{test}'), test)


class WayOutTests(RecoveryTests):
    """Sequences that had no way out, or named one that did not work."""

    def test_an_unfinished_home_operation_outlives_a_restored_root(self):
        # `/` goes back to before the first system apply, to while one ran, or to before the binding moved.
        self.attach()
        self.shaffy('apply')
        self.shaffy('apply', '--system')
        self.machine.move_supplement('ada')
        self.shaffy('supplement', 'rebind', '--path', str(self.machine.supplement('ada')))
        self.machine.set('ada', value='two')
        self.shaffy('apply', fail='validate', code=1)
        unfinished = self.machine.save()
        for number, snapshot in enumerate([p.name for p in self.machine.snapshots('root')]):
            for command in ('--resume', '--abandon'):
                with self.subTest(snapshot=number, command=command):
                    self.machine.restore(unfinished)
                    self.machine.roll_back(self.machine.kept / snapshot)
                    self.shaffy('apply', command)
                    way_out(self.machine, 'ada')

    def test_giving_up_roots_operation_leaves_an_unfinished_home_operation_alone(self):
        self.applied()
        during = self.machine.snapshots('root')[-2]
        self.shaffy('apply', fail='validate', code=1)
        self.machine.roll_back(during)
        home, root = self.machine.pending('ada')
        self.assertTrue(home and root)
        self.shaffy('apply', '--system', '--abandon')
        self.assertEqual(self.machine.pending('ada'), (home, None))
        self.assertIn('no unfinished system operation', self.shaffy('apply', '--system', '--abandon', code=1))
        way_out(self.machine, 'ada')

    def test_a_home_from_before_the_supplement_changed_takes_the_root_record_along(self):
        # `/home` goes back to while the first apply ran, under the supplement that another has replaced since.
        self.applied()
        first = self.machine.snapshots('home')[0]
        self.machine.set('ada', supplement_id='another-desktop')
        self.shaffy('supplement', 'rebind', '--path', str(self.machine.supplement('ada')), '--new-id')
        self.machine.roll_back(first)
        self.shaffy('apply', '--resume')
        restored = self.machine.save()
        way_out(self.machine, 'ada')
        self.assertEqual(self.machine.root_record('ada')['binding'], self.machine.record('ada')['binding'])
        # The same, with the state folder lost as well.
        self.machine.restore(restored)
        (self.machine.state('ada') / 'binding.json').unlink()
        way_out(self.machine, 'ada')
        # Without --new-id nothing moves.
        self.machine.restore(restored)
        before = self.machine.root_record('ada')
        path = str(self.machine.supplement('ada'))
        refused = self.shaffy('supplement', 'attach', '--supplement', path, '--adopt-system-record', code=1)
        self.assertIn('another-desktop', refused)
        self.assertEqual(self.machine.root_record('ada'), before)
        self.assertFalse(self.machine.record('ada')['system']['bound'])

    def test_a_binding_moves_without_a_root_record(self):
        self.applied()
        self.machine.roll_back(self.machine.snapshots('root')[0])
        self.assertIsNone(self.machine.root_record('ada'))
        self.machine.move_supplement('ada')
        way_out(self.machine, 'ada')

    def test_a_root_record_for_another_home_is_moved_aside_as_it_says(self):
        self.applied()
        path = self.machine.root / f'shaffy/targets/{USERS["ada"]}.json'
        path.write_text(path.read_text().replace(str(self.machine.homes / 'ada'), '/srv/elsewhere'))
        for goal in (('apply',), ('apply', '--system')):
            self.assertIn(f'move {path} aside', self.shaffy(*goal, code=1))
        path.rename(path.with_suffix('.aside'))
        self.shaffy('apply', '--system')
        way_out(self.machine, 'ada')

    def test_an_abandoned_first_system_apply_can_be_started_again_as_it_says(self):
        self.attach()
        self.shaffy('apply', '--system', fail='role', code=1)
        self.assertIn('run ./bin/shaffy apply --system again', self.shaffy('apply', '--abandon'))
        self.shaffy('apply', '--system')

    def test_a_resume_stopped_while_it_copied_a_link_resumes_again(self):
        self.attach()
        self.machine.set('ada', integration='managed')
        self.shaffy('apply')
        self.machine.set('ada', integration='disabled')
        self.shaffy('apply', fail='validate', code=1)
        state = self.machine.state('ada')
        self.stop_at(
            lambda: any(p.is_symlink() for p in state.glob('runs/*/before-resume-1/**/*')), 'apply', '--resume'
        )
        self.shaffy('apply', '--resume')
        way_out(self.machine, 'ada')

    def test_a_resume_reloads_and_starts_the_units_that_the_stopped_apply_wrote(self):
        self.attach()
        self.machine.set('ada', integration='managed')
        held = self.machine.save()
        stop, resumed = 0, 0
        while True:
            stop += 1
            self.machine.restore(held)
            if self.machine.do('ada', 'apply', stop=stop).code is not None:
                break
            if self.machine.pending('ada')[0] is None:
                continue
            with self.subTest(stop=stop):
                self.machine.do('ada', 'apply', '--resume')
                if self.machine.record('ada')['last_completed_op']:  # not after a line the stop cut in half
                    resumed += 1
                    self.assertEqual(self.machine.manager('ada')['started'], ['demo.service'])
        self.assertGreater(resumed, 10)

    def test_the_apply_after_an_abandoned_one_reloads_the_units_that_one_wrote(self):
        self.attach()
        self.machine.set('ada', integration='managed')
        self.stop_at(lambda: self.machine.units('ada'), 'apply')
        self.shaffy('apply', '--abandon')
        self.shaffy('integration', 'demo', 'adopt')
        self.assertIn('user unit files changed', self.shaffy('apply'))
        self.assertNotIn('user unit files changed', self.shaffy('apply'))

    def test_another_users_unfinished_operation_names_that_user(self):
        for user in ('ada', 'bob'):
            self.applied(user)
        self.shaffy('apply', '--system', fail='role', code=1, user='bob')
        refused = self.shaffy('apply', '--system', code=1)
        self.assertIn('of another user, bob, is unfinished', refused)
        way_out(self.machine, 'ada')
        self.assertEqual(self.machine.pending('bob'), (None, None))


class EveryStopTests(RecoveryTests):
    """Cut each command at every change it makes, press Ctrl-C there, or let the disk be full from there on, then
    follow what the tool names."""

    def every_stop(self, *command, prepare=lambda: None):
        prepare()
        held, seen = self.machine.save(), set()
        for stop in range(1, 300):
            for by in ('cut', 'interrupt', 'full'):
                self.machine.restore(held)
                with self.subTest(stop=stop, by=by):
                    found = self.machine.do('ada', *command, stop=stop, by=by)
                    if by == 'cut' and found.code is not None:
                        self.assertGreater(stop, 5)
                        return
                    if found.code:
                        self.assert_told(found, by)
                    left = self.machine.left()
                    if left not in seen:
                        seen.add(left)
                        way_out(self.machine, 'ada')
        self.fail('the command never ended')

    def assert_told(self, found, by):
        """The command that failed names the cause itself and, when it left something unfinished, what comes next."""
        self.assertRegex(found.output, {'interrupt': 'stopped|failed|could not', 'full': 'No space left'}[by])
        if self.machine.pending('ada') != (None, None):
            self.assertTrue(named(found.output), found.output)

    def test_attach(self):
        self.every_stop('supplement', 'attach', '--supplement', str(self.machine.supplement('ada')))

    def test_a_first_home_apply(self):
        def prepare():
            self.attach()
            self.machine.set('ada', integration='managed')

        self.every_stop('apply', prepare=prepare)

    def test_a_first_system_apply(self):
        self.every_stop('apply', '--system', prepare=self.attach)

    def unfinished_home(self):
        self.attach()
        self.machine.set('ada', integration='managed')
        self.shaffy('apply')
        self.machine.set('ada', value='two', integration='disabled')
        self.shaffy('apply', fail='validate', code=1)

    def test_a_home_apply_that_disables_an_integration(self):
        def prepare():
            self.unfinished_home()
            self.shaffy('apply', '--resume')
            self.machine.set('ada', value='three', integration='managed')
            self.shaffy('apply')
            self.machine.set('ada', value='four', integration='disabled')

        self.every_stop('apply', prepare=prepare)

    def test_a_home_resume(self):
        self.every_stop('apply', '--resume', prepare=self.unfinished_home)

    def test_a_home_abandon(self):
        self.every_stop('apply', '--abandon', prepare=self.unfinished_home)

    def unfinished_system(self):
        self.attach()
        self.shaffy('apply', '--system', fail='role', code=1)

    def test_a_system_resume(self):
        self.every_stop('apply', '--resume', prepare=self.unfinished_system)

    def test_a_system_abandon(self):
        self.every_stop('apply', '--abandon', prepare=self.unfinished_system)

    def test_a_rebind(self):
        self.applied()
        self.machine.move_supplement('ada')
        self.every_stop('supplement', 'rebind', '--path', str(self.machine.supplement('ada')))


if __name__ == '__main__':
    unittest.main()
