"""An apply stopped after any task of a role, and then resumed, leaves the change in effect.

Each role's production tasks run in a temporary tree, with programs that keep what is on disk apart
from what the running system has loaded. A copy of the tree after each task that changed something is
what a stop there leaves. The role runs again in every copy that has a changed file not yet loaded. A
resume that finds the files already right and skips the reload leaves the two different.
"""

import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from shaffy import bootstrap
from support import host_test

STUB = '/run/systemd/resolve/stub-resolv.conf'
MAP = 'evdev:input:b0003v1234p5678*\n KEYBOARD_KEY_70039=esc\n'
KEYRING = 'etc/systemd/system/sddm.service.d/20-shaffy-keyring.conf'
RULE = 'etc/systemd/system/shaffy-tailnet-local-networks.service'
HWDB = 'etc/udev/hwdb.d/90-shaffy-keyboard.hwdb'
# systemd, NetworkManager, Tailscale and udev, as far as loading a changed file goes. RIG/etc is the
# disk and RIG/loaded what each of them last read; `changed` on stdout is what Ansible would report.
FAKES = r"""#!/usr/bin/python3
import json, os, shutil, sys
from pathlib import Path

rig = Path(os.environ['RIG'])
units, loaded = rig / 'etc/systemd/system', rig / 'loaded'
resolver, writes_resolver = rig / 'etc/resolv.conf', rig / 'loaded/tailscale-writes-resolver'
# Started over a plain resolver file, tailscaled writes that file itself, and at once puts it back
# over a link that another program makes.
if writes_resolver.exists() and resolver.is_symlink():
    resolver.unlink()
    resolver.write_text('# from tailscaled\n')


def load(name, source):
    (loaded / name).parent.mkdir(parents=True, exist_ok=True)
    (loaded / name).write_text(source.read_text() if source.exists() else '')


match [Path(sys.argv[0]).name, *sys.argv[1:]]:
    case ['systemd', options]:
        options = json.loads(options)
        if str(options.get('daemon_reload', False)).lower() == 'true':
            shutil.rmtree(loaded / 'units', ignore_errors=True)
            shutil.copytree(units, loaded / 'units')
            print('changed')
        name = options.get('name')
        running = loaded / f'running/{name}'
        if options.get('state') == 'stopped':
            if running.exists():
                running.unlink()
                print('changed')
            writes_resolver.unlink(missing_ok=True)
        elif name and (options['state'] == 'restarted' or not running.exists()):
            if not (loaded / 'units' / name).exists():  # systemd reads a unit it does not know yet
                load(f'units/{name}', units / name)
            load(f'running/{name}', loaded / 'units' / name)
            if name == 'tailscaled.service':
                load('tailscale-dns', loaded / 'networkmanager-dns')
                if not resolver.is_symlink():
                    writes_resolver.touch()
            print('changed')
    case ['nmcli', 'general', 'reload', 'dns-full']:
        if (rig / 'networkmanager-fails').exists():
            sys.exit('NetworkManager does not answer')
        load('networkmanager-dns', rig / 'none')
        (loaded / 'networkmanager-dns').write_text(os.path.realpath(rig / 'etc/resolv.conf'))
    case ['ps', '-o', 'ppid=,comm=', '-p', _]:  # of the shell that asks, and of what started the apply
        print('1', (rig / 'started-by').read_text() if (rig / 'started-by').exists() else 'sshd-session')
    case ['tailscale', 'status', '--json']:
        print('{}')
    case ['tailscale', 'debug', 'prefs']:
        done = (loaded / 'routes').exists()
        print(json.dumps({'CorpDNS': done, 'RouteAll': done}))
    case ['tailscale', 'set', '--accept-dns=true', '--accept-routes=true']:
        load('routes', rig / 'none')
    case ['tailscale', 'set' | 'wait', _]:
        pass
    case ['systemd-hwdb', 'update']:
        load('hwdb.bin', rig / 'HWDB')
    case ['udevadm', 'trigger', *_]:
        load('keyboard', loaded / 'hwdb.bin')
    case command:
        sys.exit(f'no fake for {command}')
""".replace('HWDB', HWDB)


def _controller_ready():
    if shutil.which('mise') is None:
        return False
    where = subprocess.run(['mise', 'where', 'ansible-core'], cwd=ROOT, capture_output=True, check=False)
    return where.returncode == 0


def rehomed(node):
    """NODE with each absolute path of the system placed under the rig."""
    if isinstance(node, dict):
        return {key: rehomed(value) for key, value in node.items() if key not in ('owner', 'group')}
    if isinstance(node, list):
        return [rehomed(item) for item in node]
    return '{{ rig }}' + node if isinstance(node, str) and node.startswith(('/etc/', '/var/lib/shaffy')) else node


def conditions(task):
    when = task.get('when', [])
    return when if isinstance(when, list) else [when]


def production_tasks(role, name='main.yml'):
    """The role's tasks in the order they run, with imported files in place of the import."""
    for task in yaml.safe_load((ROOT / 'roles' / role / 'tasks' / name).read_text()):
        if 'ansible.builtin.import_tasks' in task:
            for inner in production_tasks(role, task['ansible.builtin.import_tasks']):
                yield inner | {'when': conditions(task) + conditions(inner)}
        elif name != 'preflight.yml' or '/etc/systemd' in str(task) or '-pending' in str(task):
            yield task  # the preflight's requirements are tested elsewhere


@host_test("a minute of Ansible; CI's system job runs these, tests/container/system.sh", tools=('mise',))
@unittest.skipUnless(_controller_ready(), 'the mise controller is not installed')
class OwedReloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        (self.bin / 'systemd').write_text(FAKES)
        (self.bin / 'systemd').chmod(0o755)
        for name in ('nmcli', 'tailscale', 'systemd-hwdb', 'udevadm', 'ps'):
            (self.bin / name).symlink_to('systemd')

    def write_role(self, role):
        """The role, with a copy of its tree after every task that changes something when `stops` is set."""
        target = self.root / 'roles' / role
        shutil.copytree(ROOT / 'roles' / role, target, ignore=shutil.ignore_patterns('meta'))
        steps = self.steps(production_tasks(role), itertools.count())
        (target / 'tasks/main.yml').write_text(yaml.safe_dump(steps))

    def steps(self, tasks, numbers):
        """TASKS with the rig's paths and programs, and after each that changed something a copy of the rig."""
        steps = []
        for task in tasks:
            step = rehomed(task)
            if 'block' in step:
                steps.append(
                    step | {part: self.steps(step[part], numbers) for part in ('block', 'always') if part in step}
                )
                continue
            service = step.pop('ansible.builtin.systemd_service', None)
            if service:
                step['ansible.builtin.command'] = {'argv': [str(self.bin / 'systemd'), json.dumps(service)]}
                step['register'] = '__step'
                step['changed_when'] = "'changed' in __step['stdout']"
            # What the machine must have is not the subject here, but the session it is changed from is.
            if 'ansible.builtin.assert' in step and '__tailnet_ancestors' not in str(step):
                continue
            steps.append(step)
            if step.keys() & {'ansible.builtin.stat', 'ansible.builtin.meta'} or step.get('changed_when') is False:
                continue
            step.setdefault('register', '__step')
            name = re.sub(r'\W+', '-', task['name'].lower())
            copy = f'{{{{ stops }}}}/{next(numbers):02}-{name}'
            steps.append(
                {
                    'ansible.builtin.command': {'argv': ['cp', '-a', '{{ rig }}', copy]},
                    'when': ["stops != ''", f"{step['register']}['changed']"],
                }
            )
        return steps

    def play(self, role, shaffy, rigs, stops='', fails=False):
        inventory = {
            'all': {
                'vars': {'ansible_connection': 'local', 'ansible_python_interpreter': '/usr/bin/python3'},
                'hosts': {rig.name: {'rig': str(rig), 'stops': str(stops)} for rig in rigs},
            }
        }
        (self.root / 'inventory.yml').write_text(yaml.safe_dump(inventory))
        play = {
            'hosts': 'all',
            'gather_facts': False,
            'environment': {'RIG': '{{ rig }}', 'PATH': f'{self.bin}:/usr/bin'},
            'vars': {'shaffy': shaffy, 'shaffy_target_user': 'tester', 'shaffy_target_home': '/home/tester'},
            'roles': [role],
        }
        (self.root / 'play.yml').write_text(yaml.safe_dump([play]))
        command, env = bootstrap.ansible_command(
            ROOT, 'ansible-playbook', '-i', str(self.root / 'inventory.yml'), '-f', '4', str(self.root / 'play.yml')
        )
        env |= {'ANSIBLE_ROLES_PATH': str(self.root / 'roles'), 'ANSIBLE_PIPELINING': '1'}
        played = subprocess.run(command, env=env, cwd=ROOT, capture_output=True, text=True, timeout=600, check=False)
        self.assertEqual(played.returncode != 0, fails, played.stdout[-3000:] + played.stderr)
        return played.stdout

    def assert_every_stop_is_recovered(self, role, shaffy, before, in_effect):
        """BEFORE prepares a rig, and IN_EFFECT reads what its system uses, with what it should be."""
        self.write_role(role)
        rig, stops = self.root / 'whole', self.root / 'stops'
        for folder in (rig / 'var/lib/shaffy', rig / 'etc/systemd/system', rig / 'loaded', stops):
            folder.mkdir(parents=True)
        before(rig)
        untouched = self.files(rig / 'etc')
        self.play(role, shaffy, [rig], stops)
        found, wanted = in_effect(rig)
        self.assertEqual(found, wanted)
        owing = [
            stopped
            for stopped in sorted(stops.iterdir())
            if self.files(stopped / 'etc') != untouched and in_effect(stopped)[0] != wanted
        ]
        self.assertTrue(owing)
        output = self.play(role, shaffy, [rig, *owing])
        self.assertRegex(output, r'whole +: .*changed=0 ')  # a second apply changes nothing
        for stopped in owing:
            with self.subTest(stopped_after=stopped.name):
                self.assertEqual(in_effect(stopped)[0], wanted)
                self.assertEqual(list(stopped.rglob('*-pending')), [])

    def files(self, folder):
        """What each file under FOLDER holds, a link its target."""
        return {
            path.relative_to(folder): os.readlink(path) if path.is_symlink() else path.read_text()
            for path in folder.rglob('*')
            if path.is_symlink() or path.is_file()
        }

    def file(self, rig, name, text):
        (rig / name).parent.mkdir(parents=True, exist_ok=True)
        (rig / name).write_text(text)

    def tailnet(self):
        """A rig with a plain resolver file."""
        rig = self.root / 'whole'
        for folder in (rig / 'var/lib/shaffy', rig / 'etc/systemd/system', rig / 'loaded'):
            folder.mkdir(parents=True)
        self.file(rig, 'etc/resolv.conf', 'nameserver 192.0.2.1\n')
        return rig

    def loaded(self, rig, name):
        path = rig / 'loaded' / name
        return path.read_text() if path.exists() else ''

    def test_a_new_keyboard_map(self):
        self.assert_every_stop_is_recovered(
            'keyboard',
            {'system_overrides': {'keyboard_hwdb': MAP}},
            lambda rig: None,
            lambda rig: (self.loaded(rig, 'keyboard'), MAP),
        )

    def test_a_removed_keyboard_map(self):
        def before(rig):
            for name in (HWDB, 'loaded/hwdb.bin', 'loaded/keyboard'):
                self.file(rig, name, MAP)

        self.assert_every_stop_is_recovered(
            'keyboard', {'system_overrides': {}}, before, lambda rig: (self.loaded(rig, 'keyboard'), '')
        )

    def test_automatic_login_switched_on(self):
        override = (ROOT / 'roles/login/files/shaffy-keyring.conf').read_text()
        self.assert_every_stop_is_recovered(
            'login',
            {'settings': {'login': {'autologin': True}}},
            lambda rig: self.file(rig, 'etc/pam.d/sddm-autologin', '-auth optional pam_gnome_keyring.so\n'),
            lambda rig: (self.loaded(rig, KEYRING.replace('etc/systemd/system', 'units')), override),
        )

    def test_automatic_login_switched_off(self):
        def before(rig):
            self.file(rig, 'etc/pam.d/sddm-autologin', '-auth optional pam_gnome_keyring.so\n')
            for name in (KEYRING, KEYRING.replace('etc/systemd/system', 'loaded/units')):
                self.file(rig, name, 'from an earlier apply\n')

        self.assert_every_stop_is_recovered(
            'login',
            {'settings': {}},
            before,
            lambda rig: (self.loaded(rig, KEYRING.replace('etc/systemd/system', 'units')), ''),
        )

    def test_the_tailnet_resolver_and_routing_rule(self):
        def before(rig):
            self.file(rig, 'etc/resolv.conf', 'nameserver 192.0.2.1\n')
            for name in (RULE, 'loaded/units/' + Path(RULE).name, 'loaded/running/' + Path(RULE).name):
                self.file(rig, name, 'from an earlier apply\n')

        rule = (ROOT / 'roles/tailnet/files' / Path(RULE).name).read_text()
        self.assert_every_stop_is_recovered(
            'tailnet',
            {'settings': {'tailnet': {}}},
            before,
            lambda rig: (
                (
                    os.path.realpath(rig / 'etc/resolv.conf'),
                    self.loaded(rig, 'tailscale-dns'),
                    self.loaded(rig, 'running/' + Path(RULE).name),
                ),
                (os.path.realpath(STUB), os.path.realpath(STUB), rule),
            ),
        )

    def test_a_failed_dns_reload_leaves_tailscale_running_and_is_done_by_the_next_apply(self):
        self.write_role('tailnet')
        rig = self.tailnet()
        self.file(rig, 'networkmanager-fails', '')
        shaffy = {'settings': {'tailnet': {}}}
        self.play('tailnet', shaffy, [rig], fails=True)
        self.assertTrue((rig / 'loaded/running/tailscaled.service').exists())
        self.assertTrue((rig / 'var/lib/shaffy/tailnet/dns-reload-pending').exists())
        (rig / 'networkmanager-fails').unlink()
        self.play('tailnet', shaffy, [rig])
        self.assertEqual(self.loaded(rig, 'tailscale-dns'), os.path.realpath(STUB))
        self.assertEqual(list(rig.rglob('*-pending')), [])

    def test_an_apply_over_tailscale_ssh_does_not_stop_the_daemon_that_carries_it(self):
        self.write_role('tailnet')
        rig = self.tailnet()
        self.file(rig, 'started-by', 'tailscaled')
        shaffy = {'settings': {'tailnet': {}}}
        self.assertIn('runs in a Tailscale SSH session', self.play('tailnet', shaffy, [rig], fails=True))
        self.assertEqual((rig / 'etc/resolv.conf').read_text(), 'nameserver 192.0.2.1\n')
        self.assertTrue((rig / 'loaded/running/tailscaled.service').exists())
        (rig / 'started-by').unlink()
        self.play('tailnet', shaffy, [rig])
        self.file(rig, 'started-by', 'tailscaled')
        self.play('tailnet', shaffy, [rig])  # with the resolver in place, that session can apply too

    def test_a_relative_link_to_the_stub_is_right_as_it_is(self):
        self.write_role('tailnet')
        rig = self.tailnet()
        (rig / 'etc/resolv.conf').unlink()
        (rig / 'etc/resolv.conf').symlink_to('..' + STUB)
        self.play('tailnet', {'settings': {'tailnet': {}}}, [rig])
        self.assertEqual(os.readlink(rig / 'etc/resolv.conf'), '..' + STUB)
        self.assertEqual(self.loaded(rig, 'networkmanager-dns'), '')


if __name__ == '__main__':
    unittest.main()
