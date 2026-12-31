"""Every system role applied twice, in a CachyOS container that systemd runs.

tests/container/roles.sh does the work; this test reads what each task of site.yml reported.
The applies opt in with SHAFFY_CONTAINER_TESTS=1: they need a Docker that runs as root, which
can mount the container's own file systems, and network access. SHAFFY_CONTAINER_PACKAGES=all
installs every public package, which the weekly run in CI does.
"""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
import uuid

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT

IMAGE = json.loads((ROOT / 'tests/tool-versions.json').read_text())['ci_container']
APPLIES = ('first', 'second', 'without-first', 'without-second')
# What the container does not apply, and why. A role that starts to need another line fails the
# tests below, and so does a line that is no longer true.
SETTINGS_LEFT_OUT = {
    'power.hibernation': "the swap file and the resume need the machine's own Btrfs / and its swap; "
    'tests/test_hibernation.py runs the script against a fake machine',
}
TASKS_NEVER_RUN = {
    'login: preflight | Read the mounted filesystems when the play has not': 'site.yml reads them for every role; '
    'the task serves a play that does not',
}


def _unavailable():
    if os.environ.get('SHAFFY_CONTAINER_TESTS') != '1':
        return 'set SHAFFY_CONTAINER_TESTS=1 to run the container tier'
    if shutil.which('docker') is None:
        return 'docker is not installed'
    return ''


def routine_roles():
    play = yaml.safe_load((ROOT / 'site.yml').read_text())[0]
    return [entry['role'] for entry in play['roles']]


def outcomes(output):
    """{(role, task): the outcomes Ansible printed for it} of one apply."""
    found, task = {}, None
    for line in output.splitlines():
        header = re.match(r'(?:TASK|RUNNING HANDLER) \[(?:([a-z_]+) : )?(.*)\] \*', line)
        result = re.match(r'(ok|changed|skipping|included|fatal|failed): ', line)
        if header:
            task = (header[1], header[2])
            found.setdefault(task, set())
        elif result and task:
            found[task].add(result[1])
    return found


class FixtureTests(unittest.TestCase):
    def test_the_supplement_sets_everything_a_role_reads_or_the_reason_is_listed(self):
        settings = yaml.safe_load((ROOT / 'tests/fixtures/supplements/roles/config.yaml').read_text())
        read = {
            '.'.join(re.findall(r"\['([a-z_]+)'\]", keys)[:2])
            for path in (ROOT / 'roles').rglob('*.yml')
            for keys in re.findall(r"shaffy\['settings'\]((?:\['[a-z_]+'\])+)", path.read_text())
        }
        given = {
            f'{section}.{key}' for section, values in settings.items() if isinstance(values, dict) for key in values
        }
        self.assertEqual(sorted(read - given), sorted(SETTINGS_LEFT_OUT))


@unittest.skipIf(_unavailable(), _unavailable())
class RolesContainerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name = f'shaffy-roles-{uuid.uuid4().hex[:8]}'
        cls.addClassCleanup(
            subprocess.run, ['docker', 'rm', '--force', '--volumes', name], capture_output=True, check=False
        )
        # systemd needs a cgroup tree it may write, and the mounts of roles.sh SYS_ADMIN; not
        # --privileged, which would hand this machine's own devices and terminals to the container.
        options = ['--hostname', 'shaffy-roles', '--cgroupns', 'private', '--tmpfs', '/run', '--tmpfs', '/tmp']
        options += ['--env', 'container=docker', '--volume', f'{ROOT}:/src:ro']
        for option in ('seccomp=unconfined', 'apparmor=unconfined', 'systempaths=unconfined'):
            options += ['--security-opt', option]
        for capability in ('SYS_ADMIN', 'NET_ADMIN', 'NET_RAW', 'SYS_RESOURCE'):
            options += ['--cap-add', capability]
        options += ['--device', '/dev/net/tun', '--device', '/dev/loop-control', '--device-cgroup-rule', 'b 7:* rmw']
        boot = 'mount -t cgroup2 cgroup2 /sys/fs/cgroup && exec /usr/lib/systemd/systemd'
        subprocess.run(
            ['docker', 'run', '--detach', '--name', name, *options, IMAGE, 'bash', '-c', boot],
            capture_output=True,
            check=True,
        )
        script = '/src/tests/container/roles.sh'
        packages = os.environ.get('SHAFFY_CONTAINER_PACKAGES', 'small')
        result = subprocess.run(
            ['docker', 'exec', '--env', f'SHAFFY_CONTAINER_PACKAGES={packages}', name, 'bash', script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3600,
            check=False,
        )
        cls.code, cls.output = result.returncode, result.stdout
        cls.applies = {
            name: outcomes(text) for name, text in re.findall(r'(?ms)^APPLY (\S+)$(.*?)^APPLIED \1$', result.stdout)
        }

    def setUp(self):
        self.assertEqual(self.code, 0, self.output[-6000:])
        self.assertEqual(tuple(self.applies), APPLIES)

    def changed(self, apply):
        return {task for task, found in self.applies[apply].items() if 'changed' in found}

    def test_every_role_changes_the_machine_on_the_first_apply(self):
        self.assertEqual({role for role, _ in self.changed('first')} & set(routine_roles()), set(routine_roles()))

    def test_a_second_apply_changes_nothing(self):
        self.assertEqual(self.changed('second'), set())

    def test_settings_that_go_away_are_taken_back_once(self):
        self.assertEqual(
            {role for role, _ in self.changed('without-first')}, {'keyboard', 'login', 'packages', 'power'}
        )
        self.assertEqual(self.changed('without-second'), set())

    def test_every_task_ran_or_the_reason_is_listed(self):
        ran = {
            task
            for apply in self.applies.values()
            for task, found in apply.items()
            if found != {'skipping'}  # Ansible prints no outcome for a task that ends its role
        }
        seen = {task for apply in self.applies.values() for task in apply}
        self.assertEqual({': '.join(filter(None, task)) for task in seen - ran}, set(TASKS_NEVER_RUN))


if __name__ == '__main__':
    unittest.main()
