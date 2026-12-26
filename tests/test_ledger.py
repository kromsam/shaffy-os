"""The ownership ledger's planning and crash-safe transitions."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from shaffy import ledger
from shaffy.records import RecordError
from support import disk_order

LINK = {'kind': 'wants-link', 'unit': 'a.service', 'link': '~/.config/systemd/user/default.target.wants/a.service'}
ENTRY = {'kind': 'autostart', 'path': '~/.config/autostart/A.desktop'}
KEY = {'kind': 'config-key', 'file': '~/.config/a.ini', 'keys': ['a']}


def integration(state, activation=(LINK, ENTRY), scope='home'):
    return {'state': state, 'scope': scope, 'targets': [], 'activation': list(activation)}


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.book = ledger.Ledger(self.home / 'state')

    def activate(self):
        for record in (LINK, ENTRY):
            path = ledger.expand(record.get('link') or record['path'], self.home)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to('/dev/null')

    def test_an_empty_ledger_reads_as_nothing_managed(self):
        self.assertEqual(self.book.read({'uid': 1})['integrations'], {})

    def test_an_unknown_version_is_refused(self):
        self.book.write({'ledger_version': 9, 'integrations': {}})
        with self.assertRaises(RecordError):
            self.book.read()
        self.book.path.write_text('{"ledger_version": 1, ')
        with self.assertRaises(RecordError):
            self.book.read()

    def test_a_write_is_on_the_disk_before_its_name_and_a_failed_one_changes_nothing(self):
        data = {'ledger_version': 1, 'integrations': {}}
        with disk_order() as order:
            self.book.write(data)
        folder = self.book.path.parent
        self.assertEqual(order, [('sync', self.book.path.read_text()), ('rename', 'ledger.json'), ('sync', folder)])
        self.assertEqual(oct(folder.stat().st_mode & 0o777), '0o700')
        with self.assertRaises(TypeError):
            self.book.write({**data, 'integrations': object()})
        self.assertEqual(self.book.read(), data)
        self.assertEqual(list(folder.iterdir()), [self.book.path])

    def test_every_integration_is_planned_whatever_the_ones_before_it_need(self):
        (self.home / '.config').mkdir()
        (self.home / '.config/a.ini').touch()
        (self.home / '.config/present.desktop').touch()
        present = {'kind': 'autostart', 'path': '~/.config/present.desktop'}
        absent = {'kind': 'autostart', 'path': '~/.config/absent.desktop'}
        unmet = {'file': '~/.config/a.ini', 'line': 'Path=x', 'hint': 'close the program first'}

        def entry(state, *activation, transition=None):
            return {'scope': 'home', 'state': state, 'activation': list(activation), 'transition': transition}

        def moving(op):
            return entry('managed', LINK, transition={'op': op, 'to': 'disabled', 'remaining': [LINK]})

        cases = {
            # name: (the settings, the ledger, a part of the problem or the transition as (to, activation, remaining))
            'a-system': (integration('managed', scope='system'), None, None),
            'b-dropped': (None, entry('managed', LINK), 'no longer in defaults/integrations.yml'),
            'c-abandoned': (integration('managed'), moving('op0'), 'left changing by abandoned operation op0'),
            'd-unnamed': (integration(None), entry('managed', LINK), 'the settings no longer name it'),
            'e-unnamed-off': (integration(None), entry('disabled', LINK), None),
            'f-resumed': (integration('disabled'), moving('op1'), ('disabled', [LINK], [LINK])),
            'g-taken': (
                integration('managed', (LINK, present)),
                entry('managed', LINK),
                'already present but not owned',
            ),
            'h-active': (integration('managed', (KEY,)), None, 'review it, then run ./bin/shaffy integration h-active'),
            'i-active-unready': (
                {**integration('managed', (KEY,)), 'adopt_requires': unmet},
                None,
                'close the program first, then ./bin/shaffy integration i-active-unready adopt',
            ),
            'j-waits': ({**integration('managed', (absent,)), 'activate_requires': unmet}, None, None),
            'k-waits-again': (
                {**integration('managed', (absent,)), 'activate_requires': unmet},
                entry('disabled', absent),
                None,
            ),
            'l-new': (integration('managed', (absent,)), None, ('managed', [absent], [])),
            'm-back': (
                integration('managed', (present, KEY)),
                entry('disabled', present, KEY),
                ('managed', [present, KEY], []),
            ),
            'n-off': (
                integration('disabled', (absent, KEY, present)),
                entry('managed', absent, KEY),
                ('disabled', [absent, KEY], [absent]),
            ),
            'o-grown': (
                integration('managed', (absent, KEY)),
                entry('managed', LINK, KEY),
                ('managed', [absent, KEY], [LINK]),
            ),
            'p-released': (integration('released'), entry('managed', LINK, KEY), ('released', [], [])),
        }
        problems, transitions, deferred = ledger.plan(
            {name: settings for name, (settings, _, _) in cases.items() if settings},
            {'integrations': {name: owned for name, (_, owned, _) in cases.items() if owned}},
            self.home,
            'op1',
        )
        expected = [(name, want) for name, (_, _, want) in cases.items() if isinstance(want, str)]
        self.assertEqual(len(problems), len(expected), problems)
        for (name, want), problem in zip(expected, problems, strict=True):
            self.assertIn(f'integration {name} ', problem)
            self.assertIn(want, problem)
        self.assertEqual(
            [(t['name'], (t['to'], t['activation'], t['remaining'])) for t in transitions],
            [(name, want) for name, (_, _, want) in cases.items() if isinstance(want, tuple)],
        )
        self.assertEqual(sorted(deferred), ['j-waits', 'k-waits-again'])

    def test_a_required_line_is_found_whatever_its_indentation(self):
        needs = {'adopt_requires': {'file': '~/a.ini', 'line': 'Path=x', 'hint': 'close the program first'}}
        self.assertIn("~/a.ini does not hold 'Path=x' yet", ledger.adoptable(needs, self.home))
        (self.home / 'a.ini').write_text('[Profile0]\n  Path=x\n')
        self.assertIsNone(ledger.adoptable(needs, self.home))
        self.assertIsNone(ledger.adoptable({}, self.home))

    def test_system_integrations_are_left_to_the_system_operation(self):
        result = ledger.plan({'x': integration('managed', scope='system')}, {'integrations': {}}, self.home, 'op1')
        self.assertEqual(result, ([], [], {}))

    def test_a_ledger_entry_missing_from_the_catalogue_is_refused(self):
        owned = {'integrations': {'gone': {'scope': 'home', 'state': 'managed', 'activation': []}}}
        problems, _, _ = ledger.plan({}, owned, self.home, 'op1')
        self.assertIn('integration gone release', problems[0])

    def test_disabled_and_released_without_an_entry_do_nothing(self):
        self.activate()
        integrations = {'a': integration('disabled'), 'b': integration('released')}
        self.assertEqual(ledger.plan(integrations, {'integrations': {}}, self.home, 'op1'), ([], [], {}))

    def test_disabling_resumes_its_remaining_records_after_a_crash(self):
        self.activate()
        owned = ledger.adopt({'integrations': {}}, 'a', integration('managed'), 'op0')
        _, transitions, _ = ledger.plan({'a': integration('disabled')}, owned, self.home, 'op1')
        self.assertEqual(
            ledger.removals(transitions, self.home),
            ['.config/systemd/user/default.target.wants/a.service', '.config/autostart/A.desktop'],
        )
        ledger.begin(owned, transitions, 'op1')
        writes = []

        def crash_after_first(data):
            writes.append(json.dumps(data))
            if len(writes) == 1:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            ledger.finish(owned, 'op1', self.home, crash_after_first)
        stored = json.loads(writes[0])
        self.assertEqual(stored['integrations']['a']['transition']['remaining'], [ENTRY])
        # The resume plans the same transition again; the removed link counts as done.
        _, again, _ = ledger.plan({'a': integration('disabled')}, stored, self.home, 'op1')
        ledger.begin(stored, again, 'op1')
        self.assertEqual(ledger.finish(stored, 'op1', self.home, lambda data: None), [('a', 'disabled')])
        self.assertFalse(os.path.lexists(ledger.expand(ENTRY['path'], self.home)))
        self.assertEqual(stored['integrations']['a']['state'], 'disabled')
        self.assertIsNone(stored['integrations']['a']['transition'])

    def test_replacing_activation_resumes_after_intent_and_each_removal(self):
        for crash_after in (0, 1):
            with self.subTest(crash_after=crash_after):
                self.activate()
                owned = ledger.adopt({'ledger_version': 1, 'integrations': {}}, 'a', integration('managed'), 'op0')
                replacement = {'kind': 'autostart', 'path': '~/.config/autostart/New.desktop'}
                desired = {'a': integration('managed', activation=(replacement,))}
                problems, transitions, _ = ledger.plan(desired, owned, self.home, 'op1')
                self.assertEqual(problems, [])
                self.assertEqual(len(ledger.removals(transitions, self.home)), 2)
                ledger.begin(owned, transitions, 'op1')
                self.book.write(owned)
                new_path = ledger.expand(replacement['path'], self.home)
                new_path.write_text('new activation')
                if crash_after:

                    def crash(data):
                        self.book.write(data)
                        raise KeyboardInterrupt

                    with self.assertRaises(KeyboardInterrupt):
                        ledger.finish(owned, 'op1', self.home, crash)
                stored = self.book.read()
                expected = [ENTRY] if crash_after else [LINK, ENTRY]
                self.assertEqual(stored['integrations']['a']['transition']['remaining'], expected)
                problems, again, _ = ledger.plan(desired, stored, self.home, 'op1')
                self.assertEqual(problems, [])
                self.assertEqual(again[0]['remaining'], expected)
                ledger.begin(stored, again, 'op1')
                self.assertEqual(stored['integrations']['a']['transition']['remaining'], expected)
                self.assertEqual(ledger.finish(stored, 'op1', self.home, self.book.write), [('a', 'managed')])
                self.assertEqual(new_path.read_text(), 'new activation')
                for record in (LINK, ENTRY):
                    self.assertFalse(ledger.present(record, self.home))
                self.assertEqual(ledger.plan(desired, stored, self.home, 'op2'), ([], [], {}))
                new_path.unlink()

    def test_changed_metadata_at_the_same_path_keeps_the_new_activation(self):
        self.activate()
        owned = ledger.adopt({'integrations': {}}, 'a', integration('managed'), 'op0')
        replacement = {**LINK, 'unit': 'renamed.service'}
        _, transitions, _ = ledger.plan({'a': integration('managed', (replacement, ENTRY))}, owned, self.home, 'op1')
        self.assertEqual(ledger.removals(transitions, self.home), [])
        ledger.begin(owned, transitions, 'op1')
        ledger.finish(owned, 'op1', self.home, lambda data: None)
        self.assertTrue(ledger.present(replacement, self.home))
        self.assertEqual(owned['integrations']['a']['activation'], [replacement, ENTRY])

    def test_catalogue_change_refuses_an_existing_unowned_new_path(self):
        self.activate()
        owned = ledger.adopt({'integrations': {}}, 'a', integration('managed', (LINK,)), 'op0')
        problems, transitions, _ = ledger.plan({'a': integration('managed')}, owned, self.home, 'op1')
        self.assertIn('new activation already present but not owned', problems[0])
        self.assertEqual(transitions, [])
        self.assertEqual(owned['integrations']['a']['activation'], [LINK])

    def test_an_unmet_activation_precondition_defers_instead_of_refusing(self):
        receipt = self.home / 'receipt.json'
        gated = {
            **integration('managed'),
            'activate_requires': {
                'file': '~/receipt.json',
                'json': {'status': 'verified', 'repository_id': 'abc'},
                'hint': 'back up first',
            },
        }
        problems, transitions, deferred = ledger.plan({'a': gated}, {'integrations': {}}, self.home, 'op1')
        self.assertEqual((problems, transitions), ([], []))
        self.assertIn('back up first', deferred['a'])
        receipt.write_text('{"status": "verified", "repository_id": "other"}')
        self.assertIn('a', ledger.plan({'a': gated}, {'integrations': {}}, self.home, 'op1')[2])
        receipt.write_text('{"status": "verified", "repository_id": "abc"}')
        _, transitions, deferred = ledger.plan({'a': gated}, {'integrations': {}}, self.home, 'op1')
        self.assertEqual(([t['to'] for t in transitions], deferred), (['managed'], {}))
        unresolved = {**gated, 'activate_requires': {**gated['activate_requires'], 'json': {'repository_id': None}}}
        self.assertIn('a', ledger.plan({'a': unresolved}, {'integrations': {}}, self.home, 'op1')[2])
        receipt.write_text('{"status": "verified"}')  # a receipt without the identity matches no unresolved one
        self.assertIn('a', ledger.plan({'a': unresolved}, {'integrations': {}}, self.home, 'op1')[2])

    def test_finishing_settles_each_transition_of_its_own_operation(self):
        self.activate()
        book = {'integrations': {}}
        for name, link in (('a', LINK), ('b', ENTRY), ('c', LINK), ('d', LINK)):
            ledger.adopt(book, name, integration('managed', (link,)), 'op0')
        for name, op, to in (('b', 'op1', 'disabled'), ('c', 'op0', 'disabled'), ('d', 'op1', 'released')):
            book['integrations'][name]['transition'] = {'op': op, 'to': to, 'remaining': []}
        book['integrations']['b']['transition']['remaining'] = [ENTRY]
        ledger.expand(ENTRY['path'], self.home).unlink()  # a crash came between this and the ledger's write
        self.assertEqual(ledger.removals([{'remaining': [ENTRY]}], self.home), [])
        self.assertEqual(
            ledger.finish(book, 'op1', self.home, lambda data: None), [('b', 'disabled'), ('d', 'released')]
        )
        self.assertEqual(
            {name: entry['state'] for name, entry in book['integrations'].items()},
            {'a': 'managed', 'b': 'disabled', 'c': 'managed'},
        )
        self.assertEqual(book['integrations']['c']['transition']['op'], 'op0')

    def test_only_what_became_managed_in_this_operation_is_started(self):
        book = {'integrations': {}}
        for name, state, op in (('a', 'disabled', 'op1'), ('b', 'managed', 'op0'), ('c', 'managed', 'op1')):
            record = {**LINK, 'unit': f'{name}.service'}
            ledger.adopt(book, name, integration('managed', (KEY, record)), op)['integrations'][name]['state'] = state
        self.assertEqual(ledger.units_to_start(book, 'op1'), ['c.service'])

    def test_a_managed_entry_follows_a_changed_catalogue(self):
        owned = ledger.adopt({'integrations': {}}, 'a', integration('managed', activation=(LINK,)), 'op0')
        self.assertEqual(ledger.plan({'a': integration('managed', activation=(LINK,))}, owned, self.home, 'op1')[1], [])
        _, transitions, _ = ledger.plan({'a': integration('managed')}, owned, self.home, 'op1')
        self.assertEqual([(t['to'], len(t['activation'])) for t in transitions], [('managed', 2)])
        ledger.begin(owned, transitions, 'op1')
        ledger.finish(owned, 'op1', self.home, lambda data: None)
        self.assertEqual(owned['integrations']['a']['activation'], [LINK, ENTRY])


if __name__ == '__main__':
    unittest.main()
