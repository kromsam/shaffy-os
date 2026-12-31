"""Subcommands of `bin/shaffy`: selftest, lint, check, data, diff, apply, status, outdated,
update, supplement, integration, profile and hook."""

import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]


def selftest(args):
    """Run the unittest suite in parallel (tests/runner.py), or in order with --jobs 1;
    --skip-host reproduces what CI runs."""
    # Test scaffolding is the one thing written under the checkout.
    (ROOT / 'artifacts').mkdir(exist_ok=True)
    env = dict(os.environ)
    if args.skip_host:
        env['SHAFFY_SKIP_HOST_TESTS'] = '1'
    if args.jobs == 1:
        command = [
            sys.executable,
            '-m',
            'unittest',
            'discover',
            '-s',
            str(ROOT / 'tests'),
            '-t',
            str(ROOT / 'tests'),
            '-p',
            'test_*.py',
        ]
    else:
        command = [sys.executable, str(ROOT / 'tests/runner.py'), *(['--jobs', str(args.jobs)] if args.jobs else [])]
    if args.verbose:
        command.append('-v')
    return subprocess.call(command, cwd=ROOT, env=env)


def lint(args):
    """Format and lint the checkout (lib/shaffy/lint.py)."""
    from . import lint as linter

    return linter.main(args)


def _selection_arguments(parser):
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument('--supplement', metavar='PATH', help='use this supplement')
    choice.add_argument('--without-supplement', action='store_true', help='use the public defaults only')


def _tracked_config_problem():
    """The tracked chezmoi.toml must keep the guards and the recorded state path."""
    import tomllib

    config = tomllib.loads((ROOT / 'chezmoi.toml').read_text())
    if config.get('edit', {}).get('apply') or config.get('edit', {}).get('watch'):
        return 'chezmoi.toml must not set [edit] apply or watch'
    missing = [
        name
        for name in ('apply', 'edit', 'update', 'init', 'destroy', 'purge')
        if 'bin/shaffy' not in ' '.join(config.get('hooks', {}).get(name, {}).get('pre', {}).get('args', []))
    ]
    if missing:
        return 'chezmoi.toml lacks the Shaffy OS hooks for: ' + ', '.join(missing)
    try:
        result = subprocess.run(
            [
                'chezmoi',
                '--config',
                str(ROOT / 'chezmoi.toml'),
                '--source',
                str(ROOT / 'home'),
                'dump-config',
                '--format',
                'json',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        from shaffy.bootstrap import pacman_step

        return f'missing packages: chezmoi; run {pacman_step()}'
    actual = json.loads(result.stdout).get('persistentState') if result.returncode == 0 else None
    if actual != str(chezmoi_state_path()):
        return f'chezmoi state resolves to {actual}, expected {chezmoi_state_path()}'
    return None


def chezmoi_state_path():
    """chezmoi's state file, which the tracked chezmoi.toml names."""
    return Path.home() / '.local/state/shaffy/chezmoistate.boltdb'


def _system_report():
    """System prerequisites; missing ones do not fail a check of the home."""
    from shaffy.bootstrap import problems

    found = problems(ROOT, snapshots=os.environ.get('SHAFFY_TEST_PREREQUISITES') != 'fake')
    if not found:
        print('System scope: prerequisites are in place.')
        return
    print('System scope is not ready (the home scope does not need it):')
    for problem in found:
        print(f'  - {problem}')


def check(args):
    """Validate the selection, defaults and supplement without using the cache, then a render of the home."""
    import importlib.util

    from shaffy.bootstrap import MODULES, pacman_step

    missing = [package for module, package in MODULES.items() if importlib.util.find_spec(module) is None]
    if missing:
        return _fail(f'missing packages: {", ".join(missing)}; run {pacman_step()}')
    from shaffy.loader import SettingsError, load
    from shaffy.records import RecordError, Records
    from shaffy.selection import SelectionError

    try:
        record = Records().read()
        if record:
            Records().check_target(record)
    except RecordError as error:
        return _fail(error)
    problem = _tracked_config_problem()
    if problem:
        return _fail(problem)
    if record and record['pending']:
        print(f'Note: operation {record["pending"]["op"]} is unfinished; run ./bin/shaffy status for recovery.')
    try:
        shaffy = load(ROOT, args.supplement, args.without_supplement)['shaffy']
    except SelectionError as error:
        return _fail(error)
    except SettingsError as error:
        return _fail('invalid settings:\n  ' + '\n  '.join(error.problems))
    # --no-home: the settings and their render alone, for any user, as a supplement's CI checks them.
    if not args.no_home:
        from shaffy.desktop_key import problems as desktop_key_problems
        from shaffy.folders import asset_conflicts
        from shaffy.identity import signing_note

        conflicts = asset_conflicts(shaffy['assets'], Path.home()) + desktop_key_problems()
        if conflicts:
            return _fail('the home cannot be applied as it is:\n  ' + '\n  '.join(conflicts))
        note = signing_note(shaffy['settings'], Path.home())
        if note:
            print(f'Note: {note}')
    _show(_valid_settings(shaffy))
    code = _check_render(shaffy, args)
    if code == 0 and not args.no_home:
        _system_report()
    return code


def _valid_settings(shaffy):
    """check's lines on settings that are valid: where they come from, and what they or their profiles leave to do."""
    from shaffy import sharing

    selection = shaffy['selection']
    if selection['mode'] != 'supplement':
        yield f'Settings are valid: public defaults only ({selection["source"]}).'
        return
    yield (
        f'Settings are valid: supplement {selection["supplement_id"]} at {selection["path"]} ({selection["source"]}).'
    )
    for note in shaffy['notes'] + sharing.findings(Path(selection['path']), shaffy):
        yield f'Note: {note}'


def _check_render(shaffy, args):
    """Check the dotfiles and, without --no-render, the rendered home; report the problems and return the exit
    status. Both come from a capture, as in an apply: links inside the supplement become the files they name,
    so both see exactly what an apply would."""
    import tempfile

    from shaffy.capture import CaptureError, capture
    from shaffy.dotfiles import leftovers, prepare
    from shaffy.loader import load
    from shaffy.noctalia import overlaps
    from shaffy.sandbox import RenderError, render

    with (
        tempfile.TemporaryDirectory(prefix='shaffy-check-') as keep,
        tempfile.TemporaryDirectory(prefix='shaffy-check-capture-') as state,
    ):
        supplement, dotfiles, refused = None, None, []
        if shaffy['selection']['mode'] == 'supplement' and (shaffy['dotfiles'] or not args.no_render):
            try:
                made = capture(ROOT, shaffy['selection'], state, 'check', load, dotfiles=True)
            except CaptureError as error:
                return _fail(error)
            supplement = Path(made['directory']) / 'supplement'
            captured = json.loads((Path(made['directory']) / 'settings.json').read_text())['shaffy']
            dotfiles, refused = prepare(ROOT, captured, read_only=True)
        if refused:
            return _fail('the dotfiles cannot be applied as they are:\n  ' + '\n  '.join(refused))
        if dotfiles and not args.no_home:
            for path in leftovers(Path.home()):
                print(f"Note: {path} is plain chezmoi's, a second way to change the home; move it aside.")
        if args.no_render:
            return 0
        try:
            result = render(ROOT, supplement=supplement, without=supplement is None, keep=keep)
        except RenderError as error:
            return _fail(error)
        found = [] if args.no_home else overlaps(Path(keep) / 'home/.config/noctalia', Path.home())
    if found:
        print('Noctalia keys also set by its runtime files, which load later and win:')
        for key, managed, source, runtime in found:
            state = 'same value' if managed == runtime else f'runtime has {runtime!r}'
            print(f'  {key} in {source} ({state}); promote it into a fragment or clear it deliberately')
    if result['problems']:
        indented = [problem.replace('\n', '\n    ') for problem in result['problems']]
        return _fail('the rendered home has problems:\n  ' + '\n  '.join(indented))
    print(
        f'Rendered {result["files"]} files for a synthetic user; Niri, Noctalia, Fish, tmux, the desktop '
        'entries and every TOML, YAML and JSON file validate, and a second apply changes nothing.'
    )
    return 0


def data(args):
    """Print the normalized settings as JSON, from the cache when inputs are unchanged."""
    from shaffy.fastload import main as fast_main

    argv = ['--checkout', str(ROOT)]
    if args.supplement:
        argv += ['--supplement', args.supplement]
    if args.without_supplement:
        argv.append('--without-supplement')
    return fast_main(argv)


def operation_id():
    from shaffy.records import now

    return now().replace(':', '').replace('-', '').replace('+0000', 'Z') + '-' + secrets.token_hex(3)


def _fail(message):
    print(f'shaffy: {message}', file=sys.stderr)
    return 1


def _unfinished(record):
    return (
        f'operation {record["pending"]["op"]} is unfinished; run ./bin/shaffy apply --resume first, '
        'or --abandon if it cannot be resumed'
    )


def _left_behind():
    """What a command that ended halfway leaves to do, with its command; None when that is nothing."""
    from shaffy.records import RecordError, Records, disagreements, read_root_record

    records = Records()
    try:
        record = records.read()
        if not record:
            return None
        if record['pending']:
            return _unfinished(record)
        root = read_root_record(record['target']['uid'])
        if root and record['system']['bound'] and disagreements(record, root):
            return f'the user and root records disagree; {records.settlement(record, root)}'
    except RecordError as error:
        return str(error)
    return None


def attach(args):
    """Bind this installation to a supplement, or record that it uses none."""
    from shaffy.loader import SettingsError, load
    from shaffy.records import LockedError, RecordError, Records, current_target, new_record, read_root_record
    from shaffy.selection import SelectionError

    records = Records()
    try:
        with records.lock():
            existing = records.read()
            if args.none:
                binding = {'mode': 'none', 'path': None, 'supplement_id': None}
            else:
                selection = load(ROOT, supplement=args.supplement)['shaffy']['selection']
                binding = {'mode': 'supplement', 'path': selection['path'], 'supplement_id': selection['supplement_id']}
            root = read_root_record(current_target()['uid'])
            if args.new_id and not args.adopt_system_record:
                return _fail('--new-id goes with --adopt-system-record; a first attach accepts any supplement')
            if args.adopt_system_record:
                # Recognise the root record a system apply left: it must name this user, home and
                # supplement_id, or with --new-id another supplement; its binding moves along when it differs.
                if not root:
                    return _fail('there is no root record for this user to adopt')
                if root['pending']:
                    return _fail(
                        f'root holds system operation {root["pending"]["op"]}; review it, then run '
                        './bin/shaffy apply --system --abandon before adopting'
                    )
                record = existing or new_record(binding, ROOT)
                if existing and existing['system']['bound']:
                    return _fail('this installation already knows its root record')
                if existing and existing['binding'] != binding:
                    return _fail(
                        'the selected supplement is not the one this installation is bound to; '
                        'run ./bin/shaffy supplement rebind --path PATH with it first'
                    )
                if record['target']['home'] != root['target']['home']:
                    return _fail(
                        f'the root record is for the home {root["target"]["home"]}; {records.settlement(record, root)}'
                    )
                theirs = root['binding']
                another = (binding['mode'], binding['supplement_id']) != (theirs['mode'], theirs['supplement_id'])
                if another and not args.new_id:
                    made = f'supplement {theirs["supplement_id"]} at {theirs["path"]}' if theirs['path'] else '--none'
                    return _fail(
                        f'the root record was made with {made}; name that one to go on with it, or run '
                        f'./bin/shaffy supplement attach {"--none" if args.none else "--supplement PATH"} '
                        '--adopt-system-record --new-id to move the root record to this choice'
                    )
                op = operation_id()
                if theirs != binding:
                    from shaffy.apply import ApplyError
                    from shaffy.system import SystemApply

                    try:
                        SystemApply(ROOT).rebind(record, binding, op)
                    except ApplyError as error:
                        return _fail(error)
                record['system']['bound'] = True
                records.append(
                    op,
                    'attach',
                    binding=binding,
                    checkout=str(ROOT),
                    adopt_system_record=True,
                    moved_from=theirs if theirs != binding else None,
                )
                records.write(record)
                print('Adopted the root record for this installation. Nothing was applied.')
                return 0
            if existing:
                bound = existing['binding']
                return _fail(
                    f'this installation is already bound ({bound["mode"]}'
                    + (f' at {bound["path"]}' if bound['path'] else '')
                    + '); use ./bin/shaffy supplement rebind'
                )
            if root:
                return _fail(
                    'a root record exists for this user; run this command again with '
                    '--adopt-system-record to recognise it'
                )
            op = operation_id()
            records.append(op, 'attach', binding=binding, checkout=str(ROOT))
            records.write(new_record(binding, ROOT))
    except (LockedError, RecordError, SelectionError) as error:
        return _fail(error)
    except SettingsError as error:
        return _fail('invalid settings:\n  ' + '\n  '.join(error.problems))
    where = f'supplement {binding["supplement_id"]} at {binding["path"]}' if binding['path'] else 'public defaults only'
    print(f'Bound this installation to {where}; checkout {ROOT}. Nothing was applied.')
    _print_affected_integrations()
    return 0


def _print_affected_integrations():
    """What the new binding means for the integrations: attach and rebind show them."""
    lines = _integration_report()
    if lines:
        print('Integrations this binding affects:')
        for line in lines:
            print(f'  {line}')


def rebind(args):
    """Move the binding to a relocated supplement or another checkout."""
    from shaffy.loader import SettingsError, load
    from shaffy.records import ABANDON_ROOT, LockedError, RecordError, Records, read_root_record
    from shaffy.selection import SelectionError

    records = Records()
    try:
        with records.lock():
            record = records.read()
            if not record:
                return _fail('this installation is not bound; use ./bin/shaffy supplement attach')
            records.check_target(record)
            if record['pending']:
                return _fail(_unfinished(record))
            op = operation_id()
            if args.path:
                selection = load(ROOT, supplement=args.path)['shaffy']['selection']
                old = record['binding']
                if old['supplement_id'] != selection['supplement_id'] and not args.new_id:
                    return _fail(
                        f'{args.path} holds supplement {selection["supplement_id"]}, '
                        f'not {old["supplement_id"]}; add --new-id to change it deliberately'
                    )
                new = {'mode': 'supplement', 'path': selection['path'], 'supplement_id': selection['supplement_id']}
                root = read_root_record(record['target']['uid']) if record['system']['bound'] else None
                if root and root['pending']:
                    return _fail(
                        f'root holds system operation {root["pending"]["op"]}; review it, then run {ABANDON_ROOT}'
                    )
                if root:
                    # The root record moves first, in the same operation. Without one, as after / was
                    # restored to an earlier snapshot, the next system apply writes it with this binding.
                    from shaffy.apply import ApplyError
                    from shaffy.system import SystemApply

                    try:
                        SystemApply(ROOT).rebind(record, new, op)
                    except ApplyError as error:
                        return _fail(error)
                records.append(op, 'rebind', **{'from': old, 'to': new})
                record['binding'] = new
            else:
                checkout = Path(args.checkout).expanduser().resolve()
                if not (checkout / 'bin/shaffy').is_file():
                    return _fail(f'{checkout} is not a Shaffy OS checkout')
                records.append(op, 'rebind-checkout', **{'from': record['checkout']['path'], 'to': str(checkout)})
                record['checkout'] = {'path': str(checkout)}
            records.write(record)
    except (LockedError, RecordError, SelectionError) as error:
        return _fail(error)
    except SettingsError as error:
        return _fail('invalid settings:\n  ' + '\n  '.join(error.problems))
    print('Binding updated. Nothing was applied.')
    _print_affected_integrations()
    return 0


def _integration_report(supplement=None, without=False):
    """What the next apply would refuse, change or defer for the integrations, compared with the ledger.

    Empty while an operation is unfinished: its own transitions belong to its resume.
    """
    from shaffy.ledger import Ledger, plan
    from shaffy.loader import SettingsError, load
    from shaffy.records import RecordError, Records
    from shaffy.selection import SelectionError

    try:
        record = Records().read()
        if record and record['pending']:
            return []
        integrations = load(ROOT, supplement=supplement, without=without)['shaffy']['integrations']
        owned = Ledger(Records().dir).read()
    except SettingsError, SelectionError, RecordError:
        return []  # check and apply report settings problems themselves
    problems, transitions, deferred = plan(integrations, owned, Path.home(), None)
    return (
        [f'Integration awaiting a decision: {problem}' for problem in problems]
        + [f'Integration {t["name"]}: the next apply makes it {t["to"]}' for t in transitions]
        + [
            f'Integration {name}: waits, so the next apply leaves it out: {reason}'
            for name, reason in sorted(deferred.items())
        ]
    )


def integration(args):
    """Record activation already present as owned (adopt), or stop tracking it (release)."""
    from shaffy import ledger
    from shaffy.integrations import load_catalogue
    from shaffy.loader import SettingsError, load, parse
    from shaffy.records import LockedError, RecordError, Records
    from shaffy.selection import SelectionError

    records = Records()
    try:
        with records.lock():
            record = records.read()
            if not record:
                return _fail('this installation is not bound; use ./bin/shaffy supplement attach')
            records.check_target(record)
            if record['pending']:
                return _fail(_unfinished(record))
            book = ledger.Ledger(records.dir)
            target = {'uid': record['target']['uid'], 'home': record['target']['home']}
            owned = book.read(target)
            entry = owned['integrations'].get(args.name)
            op = operation_id()
            if args.action == 'release':
                if not entry:
                    return _fail(f'integration {args.name} is not in the ownership ledger')
                del owned['integrations'][args.name]
                book.write(owned)
                records.append(op, 'ledger-release', integration=args.name, state=entry['state'])
                print(
                    f'Integration {args.name} is no longer tracked; its files and activation are '
                    'unchanged. Remove it from the settings, or set it to released.'
                )
                return 0
            catalogue, problems = load_catalogue(ROOT, parse)
            if problems:
                return _fail('\n  '.join(['defaults/integrations.yml is invalid:', *problems]))
            if args.name not in catalogue:
                return _fail(f'there is no integration {args.name} in defaults/integrations.yml')
            if catalogue[args.name]['scope'] != 'home':
                return _fail(f'integration {args.name} belongs to the system; it is adopted by a system apply')
            if entry and entry['state'] == 'managed' and not entry.get('transition'):
                return _fail(f'integration {args.name} is already managed')
            activation = catalogue[args.name].get('activation', [])
            found = [r for r in activation if ledger.present(r, Path.home())]
            if not found and entry and entry.get('transition'):
                return _fail(
                    f'integration {args.name} was left changing by an abandoned operation and '
                    f'nothing of it is active here; run ./bin/shaffy integration {args.name} release, '
                    'then apply to create it'
                )
            if not found:
                return _fail(
                    f'nothing of integration {args.name} is active here, so there is nothing to '
                    f'adopt; set integrations.{args.name}: managed and apply to create it'
                )
            integration_settings = load(ROOT)['shaffy']['integrations'][args.name]
            blocked = ledger.adoptable(integration_settings, Path.home())
            if not blocked and len(found) < len(activation):
                # Adopting part of it lets the next apply create the rest, so that must be allowed too.
                blocked = ledger.adoptable(integration_settings, Path.home(), 'activate_requires')
            if blocked:
                return _fail(f'integration {args.name} cannot be adopted yet: {blocked}')
            ledger.adopt(owned, args.name, catalogue[args.name], op)
            book.write(owned)
            records.append(
                op,
                'ledger-adopt',
                integration=args.name,
                present=[r['kind'] for r in found],
                replaced=entry and entry['state'],
            )
    except (LockedError, RecordError, SelectionError) as error:
        return _fail(error)
    except SettingsError as error:
        return _fail('invalid settings:\n  ' + '\n  '.join(error.problems))
    print(
        f'Integration {args.name} is managed and adopted: its activation already here '
        f'({len(found)} of {len(activation)} record(s)) now belongs to this installation. '
        f'Keep integrations.{args.name}: managed in the settings.'
    )
    return 0


def status(args):
    """Report the binding, checkout, unfinished work, recent events and drift."""
    from shaffy.records import RecordError, Records, read_root_record

    records = Records()
    try:
        record = records.read()
        root = read_root_record(record['target']['uid']) if record else None
    except RecordError as error:
        return _fail(error)
    if record:
        _show(_binding_status(record))
        _show(_pending_status(records, record))
        print(f'Last completed operation: {record["last_completed_op"] or "none"}')
        _show(_system_status(records, record, root))
        _show(_owned_status(records, record))
        if record['binding']['mode'] == 'supplement':
            _show(_profiles_status())
    else:
        print('Binding: not bound (run ./bin/shaffy supplement attach).')
    state = chezmoi_state_path()
    print(f'chezmoi state: {state}' if state.exists() else f'chezmoi state: none yet; the first apply creates {state}')
    dotfiles, dotfiles_drift, failed = _dotfiles_status(drift=not args.no_drift)
    _show(dotfiles)
    events = records.events(limit=5)
    if records.torn:
        print(f'Journal: {len(records.torn)} unreadable line(s) in {records.journal}')
    if events:
        print('Recent events:')
        _show(f'  {event["at"]}  {event["event"]}  {event["op"]}' for event in events)
    if args.no_drift:
        return 0
    drift = subprocess.run(chezmoi_command('status'), capture_output=True, text=True, check=False)
    if drift.returncode:
        print('Home drift: unknown; chezmoi status failed:')
        _show(f'  {line}' for line in drift.stderr.strip().splitlines()[-5:])
        return 1
    lines = drift.stdout.splitlines()
    print(f'Home drift: {len(lines)} target(s) differ from the source' if lines else 'Home drift: none')
    _show(f'  {line}' for line in lines[:10])
    _show(dotfiles_drift)
    return 1 if failed else 0


def _show(lines):
    for line in lines:
        print(line)


def _binding_status(record):
    """status's lines on what this installation is bound to, and for whom."""
    from shaffy.source import release

    binding, checkout, target = record['binding'], record['checkout']['path'], record['target']
    if binding['mode'] == 'supplement':
        yield f'Binding: supplement {binding["supplement_id"]} at {binding["path"]}'
    else:
        yield 'Binding: public defaults only'
    where = 'this checkout' if Path(checkout) == ROOT else 'another checkout'
    found = release(checkout)
    yield f'Checkout: {checkout} ({where}), ' + (f'release {found}' if found else 'no release tag')
    yield f'Target: {target["user"]} (uid {target["uid"]}), {target["home"]}'


def _pending_status(records, record):
    """status's lines on the unfinished operation: how far it came, and the command that leads out of it."""
    from shaffy.records import root_events

    pending = record['pending']
    if not pending:
        yield 'Unfinished operation: none'
        return
    op, scope = pending['op'], pending['scope']
    yield f'Unfinished operation: {op} ({scope}, {pending["phase"]}, started {pending["started_at"]})'
    yield f'  Began in checkout {pending["checkout"]}.'
    uid = record['target']['uid']
    events = root_events(uid, op) if scope == 'system' else [e for e in records.events() if e['op'] == op]
    starts = [event for event in events if event.get('event') in ('phase-start', 'resume-start')]
    if scope == 'system':
        yield f'  {_system_way_out(uid, op, starts)}'
    elif starts:
        yield (
            f'  Home files may be partly written. Snapper pre snapshot {starts[-1]["pre_snapshot"]}; copies of the '
            f'changing files in {starts[-1]["copies"]}. Run ./bin/shaffy apply --resume to finish from the '
            'captured settings, or ./bin/shaffy apply --abandon if it cannot be resumed.'
        )
    else:
        yield '  Nothing was written yet. Run ./bin/shaffy apply --resume to clear it.'


def _system_way_out(uid, op, starts):
    """Where root stands with an unfinished system operation, and what to run. `starts` are the events with
    which root began to change the system."""
    from shaffy.system import root_stands

    stands = root_stands(uid, op)
    if stands == 'untaken':
        return 'Root has not taken it. Run ./bin/shaffy apply --resume to clear it.'
    if stands == 'complete':
        return 'Root has completed it. Run ./bin/shaffy apply --resume to record that.'
    if stands == 'ended':
        return 'Root is done with it. Run ./bin/shaffy apply --resume to clear it.'
    if stands == 'held' and not starts:
        return 'Root took the operation but changed nothing yet. Run ./bin/shaffy apply --resume.'
    if stands == 'held':
        way_out = (
            'run ./bin/shaffy apply --resume to finish from the captured settings, or '
            './bin/shaffy apply --abandon if it cannot be resumed.'
        )
    else:
        way_out = (
            'review it, then run ./bin/shaffy apply --abandon: root no longer holds the operation, '
            'so it cannot be resumed.'
        )
    return f'The system may be partly changed. Snapper pre snapshots {starts[-1]["pre"]}; {way_out}'


def _system_status(records, record, root):
    """status's lines on root's record: what it completed, and how to settle a disagreement with the user's."""
    from shaffy.records import disagreements

    bound = record['system']['bound']
    if not root:
        yield (
            'System: bound, but the root record is missing; run ./bin/shaffy apply --system to write it again'
            if bound
            else 'System: not applied yet'
        )
        return
    yield (
        f'System: bound {"yes" if bound else "no"}; last completed {root["last_completed_op"] or "none"}; '
        f'unfinished {root["pending"]["op"] if root["pending"] else "none"}'
    )
    if record['pending'] and record['pending']['scope'] == 'system':
        return  # _pending_status says what to do about it
    problems = disagreements(record, root) if bound else []
    for problem in problems:
        yield f'  Records disagree: {problem}'
    if problems or root['pending']:
        yield f'  To settle it, {records.settlement(record, root)}'
    if not bound:
        yield (
            '  Records disagree: a root record exists but the user record does not know it; run '
            './bin/shaffy supplement attach --adopt-system-record'
        )


def _owned_status(records, record):
    """status's lines on the integrations this installation owns, the next apply's changes to them and the backup."""
    from shaffy import backup
    from shaffy.ledger import Ledger
    from shaffy.records import RecordError

    pending = record['pending']
    try:
        owned = Ledger(records.dir).read()['integrations']
    except RecordError as error:
        yield f'Integrations: {error}'
        owned = {}
    for name, entry in sorted(owned.items()):
        transition = entry.get('transition')
        yield (
            f'Integration {name}: {entry["state"] or "not yet managed"}'
            + (' (adopted)' if entry.get('adopted') else '')
            + (f'; changing to {transition["to"]} in operation {transition["op"]}' if transition else '')
        )
        if transition and not (pending and pending['op'] == transition['op']):
            yield (
                '  Left by an abandoned operation; review it, then run '
                f'./bin/shaffy integration {name} adopt or release.'
            )
    if not pending:
        yield from _integration_report()
    yield from backup.report(records.dir / 'home-backup', owned.get('backup', {}).get('state') == 'managed')


def _profiles_status():
    """status's lines on the profiles the bound supplement uses, from the cached settings."""
    from shaffy import sharing
    from shaffy.fastload import load_data
    from shaffy.loader import SettingsError
    from shaffy.selection import SelectionError

    try:
        shaffy = load_data(ROOT)['shaffy']
    except (SelectionError, SettingsError) as error:
        return [f'Profiles: unknown; {error}']
    return sharing.summary(Path(shaffy['selection']['path']), shaffy)


def _named_dotfiles(strict=False):
    """The dotfiles folder the live settings name, from the cached settings; None without one.

    Unless STRICT, a selection or settings problem counts as none: the command reports it as it
    always has.
    """
    from shaffy.fastload import load_data
    from shaffy.loader import SettingsError
    from shaffy.selection import SelectionError

    try:
        return load_data(ROOT)['shaffy']['dotfiles']
    except SelectionError, SettingsError:
        if strict:
            raise
        return None


def _dotfiles_status(drift):
    """status's lines on the dotfiles, where they are and what the next apply refuses, then with DRIFT
    their drift, and whether reading it failed.

    Read from a temporary capture of the selection as it is now, as an apply would read it.
    """
    from shaffy.capture import CaptureError
    from shaffy.dotfiles import preview, state_path
    from shaffy.loader import SettingsError
    from shaffy.selection import SelectionError

    try:
        reference = _named_dotfiles(strict=True)
    except (SelectionError, SettingsError) as error:
        return [f'Dotfiles: unknown; {error}'], [], False
    if not reference:
        note = f'  An earlier dotfiles pass left its files in place, unmanaged; {state_path()} is unused.'
        return ['Dotfiles: none'] + ([note] if state_path().exists() else []), [], False
    lines = [f'Dotfiles: {reference} in the supplement; chezmoi state {state_path()}']
    if not drift:
        return lines, [], False
    try:
        with preview(ROOT) as (_, dotfiles, refused):
            lines += [f'  The next apply refuses: {problem}' for problem in refused]
            found = dotfiles.run('status') if dotfiles else None
    except (SelectionError, SettingsError, CaptureError) as error:
        return [*lines, f'  The dotfiles cannot be previewed: {error}'], [], False
    if found is None:
        return lines, [], False
    if found.returncode:
        tail = [f'  {line}' for line in found.stderr.strip().splitlines()[-5:]]
        return lines, ['Dotfiles drift: unknown; chezmoi status failed:', *tail], True
    changed = found.stdout.splitlines()
    summary = f'Dotfiles drift: {len(changed)} target(s) differ from the source' if changed else 'Dotfiles drift: none'
    return lines, [summary] + [f'  {line}' for line in changed[:10]], False


def profile(args):
    """Vendor, update or remove the profiles in a supplement's profiles/ folder, draft a fix for
    an author or Shaffy OS (lib/shaffy/vendor.py, lib/shaffy/sharing.py), or check an author's
    profile repository (lib/shaffy/authoring.py). Each prints what they return, and a refusal as
    `shaffy: ...` with exit status 1, every line without a control or format character, which an
    author's text could plant to drive the terminal. propose writes its patch to stdout, never to
    a terminal, and the rest to stderr. Nothing is sent anywhere."""
    from shaffy import pins, sharing, vendor
    from shaffy.selection import SelectionError, resolve

    def show(lines, stream=sys.stdout):
        text = '\n'.join(map(str, lines))
        print('\n'.join(pins.printable(line) for line in text.split('\n')), file=stream, flush=True)

    def refuse(message):
        show([f'shaffy: {message}'], sys.stderr)
        return 1

    if args.action == 'check':  # an author's repository; a supplement adds only its private values
        from shaffy.authoring import check_repository

        report = check_repository(ROOT, args.path, args.supplement)
        show(report.lines())  # before the refusal on stderr
        if report.problems:
            return refuse(f'profile check found {report.problems} problem{"s" * (report.problems != 1)}')
        return 0
    if args.action == 'propose' and args.to == 'shaffy' and not args.id:
        show(sharing.propose_shaffy(None, ROOT, key=args.key))  # needs no supplement
        return 0
    if args.action == 'propose' and args.to == 'author':
        if not args.id:
            return refuse('name the profile: ./bin/shaffy profile propose OWNER/NAME')
        if sys.stdout.isatty():  # the patch holds the author's bytes and the edits as they are
            return refuse(
                'propose writes a patch, which a terminal would show unfiltered; redirect it into a file: '
                f'./bin/shaffy profile propose {args.id} > {args.id.replace("/", "-")}.patch'
            )
    try:
        selection = resolve(args.supplement)
    except SelectionError as error:
        return refuse(error)
    if selection['mode'] != 'supplement':
        return refuse('no supplement is bound; pass --supplement PATH, or bind one with ./bin/shaffy supplement attach')
    root = Path(selection['path'])
    try:
        with pins.Upstream() as upstream:
            if args.action == 'propose' and args.to == 'shaffy':
                show(sharing.propose_shaffy(root, ROOT, args.id, args.key))
                return 0
            if args.action == 'propose':
                patch, header = sharing.propose(root, ROOT, args.id, upstream)
                show(header, sys.stderr)
                sys.stdout.write(patch)
                return 0
            if args.action == 'remove':
                show(vendor.remove(root, ROOT, args.ids, args.force))
                return 0
            if args.action == 'add':
                outcome = vendor.add(root, ROOT, args.source, args.names, args.ref, upstream)
            else:
                outcome = vendor.update(root, ROOT, args.ids, args.ref, upstream)
    except vendor.ProfileError as error:
        return refuse(error)
    if outcome.reviews or outcome.loaded:
        show(outcome.lines())
    for refusal in outcome.refused:
        refuse(refusal)
    return 1 if outcome.refused else 0


def outdated(args):
    """Report what can be updated, from packages to this repository's pins; changes nothing."""
    from shaffy.updates import report

    for section in report(ROOT, Path.home(), pins=not args.no_pins):
        print(f'{section.title}: {section.summary}')
        for line in section.lines:
            print(f'  {line}')
    print(
        'The machine: ./bin/shaffy update (docs/UPDATING.md). The repository pins and removals are the '
        "maintainers' work and reach the machine with a release (MAINTAINING.md)."
    )
    return 0


def update(args):
    """Update the packages and the user installs in order, stopping at the first failure."""
    from shaffy import updates
    from shaffy.records import RecordError, Records

    if os.geteuid() == 0:
        return _fail('run as the desktop user; sudo asks for the password where it is needed')
    try:
        record = Records().read()
    except RecordError as error:
        return _fail(error)
    if record and record['pending']:
        return _fail(
            f'operation {record["pending"]["op"]} is unfinished; resume or abandon it first (./bin/shaffy status)'
        )
    if record and Path(record['checkout']['path']) != ROOT:
        # The user installs check that the home was rendered from this checkout.
        return _fail(
            f'this installation applies from {record["checkout"]["path"]}; run the update there, '
            'so that its pins are the ones the applies use'
        )
    steps = [step for step in updates.steps(ROOT, Path.home()) if not (args.skip_packages and step.packages)]
    if not args.skip_packages and not sys.stdin.isatty():
        return _fail(
            'the package upgrades ask for confirmation and the sudo password in a terminal; '
            'run it in one, or pass --skip-packages'
        )
    code = updates.run(steps)
    if code == 0:
        print(
            'Done. ./bin/shaffy outdated shows what is left; a new Shaffy OS release reaches the '
            'machine through an apply (docs/UPDATING.md).'
        )
    return code


def _chezmoi_arguments():
    """chezmoi's own argument vector; CHEZMOI_ARGS joins it with spaces, which loses quoting.

    The hook runs as `sh -c 'exec bin/shaffy hook'`, so its parent is chezmoi; its
    command line is used when it matches CHEZMOI_ARGS.
    """
    joined = os.environ.get('CHEZMOI_ARGS', '')
    try:
        with open(f'/proc/{os.getppid()}/cmdline', 'rb') as stream:
            parent = [a.decode(errors='surrogateescape') for a in stream.read().split(b'\0')[:-1]]
    except OSError:
        parent = []
    return parent if ' '.join(parent) == joined else joined.split()


def hook(args):
    """Called by chezmoi's configuration hooks; refuse direct changes."""
    from shaffy.guard import refusal

    message = refusal(
        os.environ.get('CHEZMOI_COMMAND', ''), _chezmoi_arguments()[1:], mode=os.environ.get('SHAFFY_OP_MODE')
    )
    if message:
        print(message, file=sys.stderr)
        return 1
    return 0


def chezmoi_command(*arguments):
    return ['chezmoi', '--config', str(ROOT / 'chezmoi.toml'), '--source', str(ROOT / 'home'), *arguments]


def diff(args):
    """Show home changes. An explicit selection is previewed from a frozen capture."""
    from shaffy.capture import CaptureError, capture
    from shaffy.dotfiles import prepare, preview
    from shaffy.loader import SettingsError, load
    from shaffy.records import Records
    from shaffy.selection import SelectionError, resolve, state_dir

    env = dict(os.environ)
    if args.supplement or args.without_supplement:
        try:
            selection = resolve(args.supplement, args.without_supplement)
            op = operation_id()
            Records().append(op, 'preview', selection=selection)
            manifest = capture(ROOT, selection, state_dir(), op, load, dotfiles=True)
        except (SelectionError, CaptureError) as error:
            return _fail(error)
        except SettingsError as error:
            return _fail('invalid settings:\n  ' + '\n  '.join(error.problems))
        env.update(SHAFFY_OP=op, SHAFFY_OP_MODE='preview', SHAFFY_OP_CAPTURE=manifest['directory'])
        for line in _integration_report(supplement=args.supplement, without=args.without_supplement):
            print(line, file=sys.stderr)
        print(
            f'Previewing {(selection["mode"] == "supplement" and selection["path"]) or "the public defaults"}'
            f' from capture {op}.',
            file=sys.stderr,
        )
        try:
            shaffy = json.loads((Path(manifest['directory']) / 'settings.json').read_text())['shaffy']
            return _diff(env, args.paths, shaffy['dotfiles'], *prepare(ROOT, shaffy, read_only=True))
        finally:
            import shutil

            shutil.rmtree(Path(manifest['directory']).parent, ignore_errors=True)
    for line in _integration_report():
        print(line, file=sys.stderr)
    if not _named_dotfiles():
        return subprocess.run(chezmoi_command('diff', *args.paths), env=env, check=False).returncode
    try:
        with preview(ROOT) as found:
            return _diff(env, args.paths, *found)
    except (SelectionError, SettingsError, CaptureError) as error:
        # Shaffy OS's own diff reports the same selection or settings problem as it always has.
        print(f'shaffy: the dotfiles cannot be previewed: {error}', file=sys.stderr)
        return subprocess.run(chezmoi_command('diff', *args.paths), env=env, check=False).returncode


def _diff(env, paths, reference, dotfiles, refused):
    """Shaffy OS's diff, then the dotfiles' under a header, each PATH sent to the pass that manages it.

    chezmoi refuses a path its source does not manage, so a path the dotfiles manage as a file
    goes to them alone, and a folder both manage goes to both. Exits with the larger code.
    """
    if refused:
        print('The next apply refuses the dotfiles:\n  ' + '\n  '.join(refused), file=sys.stderr)
    own, theirs = list(paths), []
    if dotfiles and paths:

        def managed(include):
            listed = dotfiles.run('managed', '--include', include, '--path-style', 'absolute').stdout
            return set(listed.splitlines())

        everything, files = managed('all'), managed('files,symlinks,remove')
        theirs = [path for path in paths if os.path.abspath(path) in everything]
        own = [path for path in paths if os.path.abspath(path) not in files]
    code = subprocess.run(chezmoi_command('diff', *own), env=env, check=False).returncode if own or not paths else 0
    if dotfiles and (theirs or not paths):
        print(f'# Dotfiles: {reference} in the supplement', flush=True)
        shown = dotfiles.run('diff', '--no-pager', *theirs)
        sys.stdout.write(shown.stdout)
        sys.stderr.write(shown.stderr)
        code = max(code, shown.returncode)
    return code


def apply(args):
    """Apply the home or the system through its operation protocol."""
    from shaffy.records import RecordError, Records

    try:
        record = Records().read()
    except RecordError as error:
        return _fail(error)
    pending = record and record['pending']
    system_pending = bool(pending and pending.get('scope') == 'system')
    if system_pending and args.resume:
        from shaffy.system import run as run_system

        return run_system(ROOT, pending['op'], resume=True)
    # --system --abandon also clears a root `pending` the user record does not know (after a rollback),
    # and never touches an unfinished home operation beside it.
    if args.abandon and (system_pending or args.system):
        from shaffy.system import run as run_system

        return run_system(ROOT, None, abandon=True)
    if args.system and not (args.resume or args.abandon):
        if args.supplement:
            return _fail('--supplement is for home applies; a system apply uses the binding')
        from shaffy.system import run as run_system

        return run_system(ROOT, operation_id(), checkout_override=args.checkout, tags=args.tags)
    if args.tags:
        return _fail('--tags selects system roles; use it with --system')
    from shaffy.apply import run

    return run(
        ROOT,
        chezmoi_command,
        operation_id(),
        supplement=args.supplement,
        resume=args.resume,
        abandon=args.abandon,
        checkout_override=args.checkout,
    )


def main(argv):
    parser = argparse.ArgumentParser(prog='shaffy', description='Shaffy OS setup commands.')
    commands = parser.add_subparsers(dest='command', required=True, metavar='command')
    test = commands.add_parser('selftest', help='run the test suite')
    test.add_argument('--skip-host', action='store_true', help='skip tests bound to this machine, as CI does')
    test.add_argument(
        '-j',
        '--jobs',
        type=int,
        metavar='N',
        help='worker processes (default: one per CPU); 1 runs plain unittest in order',
    )
    test.add_argument('-v', '--verbose', action='store_true', help='list every test')
    test.set_defaults(run=selftest)
    tidy = commands.add_parser('lint', help='format and lint the checkout, one tool per language (STYLE.md)')
    tidy.add_argument('paths', nargs='*', metavar='PATH', help='files or directories; default: the checkout')
    tidy.add_argument('--fix', action='store_true', help='let the formatters and safe fixes rewrite the files')
    tidy.add_argument('--changed', action='store_true', help='only the files that differ from HEAD')
    tidy.add_argument('--hook', action='store_true', help='read a Claude Code or Codex hook event on stdin')
    tidy.add_argument(
        '--supplement',
        nargs='?',
        const='',
        metavar='PATH',
        help='lint the bound supplement, or the one named, by the same rules',
    )
    tidy.set_defaults(run=lint)
    validate = commands.add_parser('check', help='validate the settings and a sandboxed render; changes nothing')
    _selection_arguments(validate)
    validate.add_argument(
        '--no-render', action='store_true', help='validate the settings only, without rendering the home'
    )
    validate.add_argument(
        '--no-home',
        action='store_true',
        help="leave out this machine's home and system: the settings and their render alone, as CI checks them",
    )
    validate.set_defaults(run=check)
    show = commands.add_parser('data', help='print the effective settings as JSON')
    _selection_arguments(show)
    show.set_defaults(run=data)
    preview = commands.add_parser('diff', help='show what an apply would change in the home')
    _selection_arguments(preview)
    preview.add_argument('paths', nargs='*', help='limit the diff to these targets')
    preview.set_defaults(run=diff)
    change = commands.add_parser('apply', help='apply the bound settings to the home')
    scope = change.add_mutually_exclusive_group()
    scope.add_argument('--home', action='store_true', help='apply the home (the default)')
    scope.add_argument(
        '--system', action='store_true', help='apply the system through Ansible; sudo asks for the password'
    )
    recovery = change.add_mutually_exclusive_group()
    recovery.add_argument('--resume', action='store_true', help='finish an interrupted operation')
    recovery.add_argument(
        '--abandon', action='store_true', help='give up an operation that cannot be resumed; deletes nothing'
    )
    change.add_argument(
        '--tags', metavar='TAGS', help='with --system, apply only these roles (comma-separated Ansible tags)'
    )
    change.add_argument('--checkout', metavar='PATH', help='apply once from this checkout instead of the bound one')
    change.add_argument(
        '--supplement', metavar='PATH', help='must be the bound supplement; use diff to preview another'
    )
    change.set_defaults(run=apply)
    guard = commands.add_parser('hook', help=argparse.SUPPRESS)
    guard.add_argument('name')
    guard.set_defaults(run=hook)
    report = commands.add_parser('status', help='report the binding, unfinished work and drift')
    report.add_argument('--no-drift', action='store_true', help='skip the chezmoi drift check')
    report.set_defaults(run=status)
    behind = commands.add_parser('outdated', help='report what can be updated; changes nothing')
    behind.add_argument('--no-pins', action='store_true', help="leave out this repository's own pins")
    behind.set_defaults(run=outdated)
    upgrade = commands.add_parser('update', help='update the packages and the user installs, in order')
    upgrade.add_argument('--skip-packages', action='store_true', help='leave out pacman and the AUR, which need sudo')
    upgrade.set_defaults(run=update)
    supplement = commands.add_parser('supplement', help='bind this installation to settings')
    actions = supplement.add_subparsers(dest='action', required=True, metavar='action')
    bind = actions.add_parser('attach', help='bind an unbound installation; applies nothing')
    choice = bind.add_mutually_exclusive_group(required=True)
    choice.add_argument('--supplement', metavar='PATH', help='the settings repository to use')
    choice.add_argument('--none', action='store_true', help='record that no supplement is used')
    bind.add_argument(
        '--adopt-system-record',
        action='store_true',
        help='recognise the root record an earlier system apply left; as root, moves at most its binding',
    )
    bind.add_argument(
        '--new-id', action='store_true', help='with --adopt-system-record, move a root record of another supplement'
    )
    bind.set_defaults(run=attach)
    move = actions.add_parser('rebind', help='follow a relocated supplement or checkout')
    target = move.add_mutually_exclusive_group(required=True)
    target.add_argument('--path', metavar='PATH', help="the supplement's new location")
    target.add_argument('--checkout', metavar='PATH', help='the checkout to apply from')
    move.add_argument('--new-id', action='store_true', help='accept a supplement with a different supplement_id')
    move.set_defaults(run=rebind)
    own = commands.add_parser('integration', help='record or release ownership of an integration')
    own.add_argument('name', help='an integration from defaults/integrations.yml')
    own.add_argument(
        'action',
        choices=('adopt', 'release'),
        help='adopt: record its activation already here as managed; release: stop tracking it and change nothing',
    )
    own.set_defaults(run=integration)
    shared = commands.add_parser(
        'profile',
        help="vendor, update, remove and propose fixes to other people's profiles, or check your own "
        '(docs/PROFILES.md)',
    )
    verbs = shared.add_subparsers(dest='action', required=True, metavar='action')
    vendoring = verbs.add_parser('add', help='vendor profiles from a repository into profiles/; config.yaml is yours')
    vendoring.add_argument('source', help='OWNER/REPO on GitHub, or the https URL of a Git repository')
    vendoring.add_argument('names', nargs='+', metavar='NAME', help="a profile's folder in that repository")
    vendoring.add_argument(
        '--ref',
        default='HEAD',
        help='the branch, tag or commit to vendor and follow (default: HEAD, the default branch)',
    )
    renewing = verbs.add_parser('update', help="take a newer commit; shows the author's commits and what runs code")
    renewing.add_argument('ids', nargs='*', metavar='ID', help='OWNER/NAME; default: every vendored profile')
    renewing.add_argument('--ref', help='follow this branch, tag or commit from now on')
    dropping = verbs.add_parser('remove', help='delete vendored profiles that config.yaml no longer lists')
    dropping.add_argument('ids', nargs='+', metavar='ID', help='OWNER/NAME')
    dropping.add_argument(
        '--force', action='store_true', help='delete a copy with hand edits, or a folder without a lock entry, too'
    )
    drafting = verbs.add_parser(
        'propose',
        help='draft your edits of a profile for its author, or a need profiles lack for Shaffy OS; sends nothing',
    )
    drafting.add_argument('id', nargs='?', metavar='ID', help='OWNER/NAME of the vendored profile')
    drafting.add_argument(
        '--to',
        choices=('author', 'shaffy'),
        default='author',
        help="author: a patch of your edits (stdout) against the vendored commit; shaffy: a Shaffy OS issue's draft",
    )
    drafting.add_argument('--key', help='with --to shaffy, the setting a profile was refused, as its error named it')
    checking = verbs.add_parser(
        'check',
        help='check a profile repository before you publish it; lints a copy of what vendoring reads, '
        'runs none of its files and changes nothing',
    )
    checking.add_argument('path', nargs='?', default='.', metavar='PATH', help='the repository (default: here)')
    for verb in (vendoring, renewing, dropping, drafting, checking):
        verb.add_argument(
            '--supplement',
            metavar='PATH',
            help='this supplement instead of the bound one (check: the private values its scan adds)',
        )
    shared.set_defaults(run=profile)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except KeyboardInterrupt:
        _fail(f'stopped; {_left_behind() or "no operation is unfinished"}')
        return 130
    except ModuleNotFoundError as error:
        from shaffy.bootstrap import MODULES, pacman_step

        if error.name not in MODULES:
            raise
        return _fail(f'missing packages: {MODULES[error.name]}; run {pacman_step()}')
    except (OSError, subprocess.SubprocessError) as error:
        # A full disk, a missing program or permission: a cause outside this code. A fault in it keeps its traceback.
        return _fail('\n  '.join(filter(None, (str(error), _left_behind()))))
