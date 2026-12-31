"""Swap and resume for hibernation, against a fake CachyOS in a temporary root: Btrfs on LUKS, Limine
and CachyOS's entry tool, whose commands act on the files there."""

import contextlib
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT

SCRIPT = runpy.run_path(str(ROOT / 'scripts/configure-hibernation.py'))
GIB = 1024**3
UUID = '01234567-89ab-cdef-0123-456789abcdef'
DEVICE = '/dev/mapper/luks-00000000-0000-0000-0000-000000000000'
MACHINE_ID = '0123456789abcdef0123456789abcdef'
KERNELS = {'6.18.1-1-cachyos': 'linux-cachyos', '6.12.60-1-cachyos-lts': 'linux-cachyos-lts'}
BASE = f'quiet splash rw rootflags=subvol=/@ root={DEVICE}'
OFFSET = 533760
OURS = [f'resume=UUID={UUID}', f'resume_offset={OFFSET}']
DROPIN = 'etc/limine-entry-tool.d/90-shaffy-hibernation.conf'
FSTAB = (
    '# /etc/fstab: static file system information.\n'
    '/dev/vda1 /boot vfat defaults,umask=0077 0 2\n'
    f'{DEVICE} / btrfs subvol=/@,defaults,noatime,compress=zstd:1 0 0\n'
    f'{DEVICE} /home btrfs subvol=/@home,defaults,noatime,compress=zstd:1 0 0\n'
    'tmpfs /tmp tmpfs defaults,noatime,mode=1777 0 0\n'
)
BLOCK = (
    '# BEGIN Managed by Shaffy OS (the power role): power.hibernation\n'
    f'UUID={UUID} /swap btrfs subvol=/@swap,noatime,nofail 0 0\n'
    '/swap/swapfile none swap defaults,pri=10 0 0\n'
    '# END Managed by Shaffy OS (the power role): power.hibernation\n'
)
BOOT_HOOKS = ('etc/boot/hooks/pre.d/10-limine-reset-enroll', 'etc/boot/hooks/post.d/90-limine-enroll-config')
WRITES = ('mount', 'umount', 'swapon', 'swapoff', 'systemctl', 'limine-mkinitcpio', 'create', 'mkswapfile')


class FakeMachine:
    """A fresh CachyOS installation in `root`; called as the script's runner, it acts on it."""

    def __init__(self, root):
        self.root, self.calls, self.top = root, [], None
        self.subvolumes = ['@', '@home']
        self.mounts = {
            '/': {'source': f'{DEVICE}[/@]', 'fstype': 'btrfs', 'fsroot': '/@', 'uuid': UUID},
            '/boot': {'source': '/dev/vda1', 'fstype': 'vfat', 'fsroot': '/', 'uuid': None},
        }
        self.swaps = {'/dev/zram0': 100}
        self.swapfiles = set()  # the files mkswapfile made, which blkid and map-swapfile accept
        self.store = root / '.subvolume-swap'  # what @swap holds while it is not mounted at /swap
        self.fail, self.skip, self.duplicate, self.partial = set(), set(), False, False
        self.hooks_fail, self.hooks_last, self.signed, self.keys = set(), True, False, True
        self.esp, self.noise, self.status_fails, self.device_type = 'boot', '', False, 'crypt'
        self.cmdlines = {}
        files = {
            'etc/fstab': FSTAB,
            'etc/default/limine': f'ESP_PATH="/boot"\nKERNEL_CMDLINE[default]+="{BASE}"\nBOOT_ORDER="*, *lts"\n',
            'etc/limine-entry-tool.conf': '#KERNEL_CMDLINE[default]+=resume=/dev/example\nENABLE_VERIFICATION=yes\n',
            'etc/mkinitcpio.conf': 'MODULES=()\nHOOKS=(base systemd autodetect microcode kms modconf block keyboard '
            'sd-vconsole plymouth sd-encrypt filesystems)\n',
            'etc/mkinitcpio.conf.d/10-limine-snapper-sync.conf': 'HOOKS+=(sd-btrfs-overlayfs)\n',
            'etc/machine-id': MACHINE_ID + '\n',
            'etc/os-release': 'NAME="CachyOS Linux"\nPRETTY_NAME="CachyOS"\n',
            'etc/snapper/configs/root': 'SUBVOLUME="/"\n',
            **dict.fromkeys(BOOT_HOOKS, '#!/bin/sh\n'),
            'usr/bin/limine-entry-tool': '',
            'usr/bin/limine-mkinitcpio': '',
            'proc/cmdline': BASE + '\n',
            'proc/meminfo': 'MemTotal:        1048576 kB\n',
            'sys/power/resume': '0:0\n',
            'sys/power/resume_offset': '0\n',
            f'sys/fs/btrfs/{UUID}/devices/dm-0': '',
            **{f'usr/lib/modules/{version}/modules.builtin': '' for version in KERNELS},
        }
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        for hook in BOOT_HOOKS:
            (root / hook).chmod(0o755)
        for folder in ('etc/limine-entry-tool.d', 'run', 'boot'):
            (root / folder).mkdir(exist_ok=True)
        self.write_swaps()
        self.regenerate()

    def host(self, path):
        return self.root / path.lstrip('/')

    def write_swaps(self):
        lines = ['Filename\tType\tSize\tUsed\tPriority'] + [f'{n}\tfile\t1\t0\t{p}' for n, p in self.swaps.items()]
        self.host('/proc/swaps').write_text('\n'.join(lines) + '\n')

    def cmdline(self, kernel):
        """The entry tool's command line: a key's = replaces and += appends, in its load order."""
        lines = {}
        for path in [*sorted(self.host('/etc/limine-entry-tool.d').glob('*.conf')), self.host('/etc/default/limine')]:
            for line in path.read_text().splitlines():
                match = re.fullmatch(r'KERNEL_CMDLINE\[([\w.-]+)\](\+?)=(.*)', line.strip())
                if match:
                    value = match[3].strip().removeprefix('"').removesuffix('"')
                    lines[match[1]] = f'{lines.get(match[1], "")} {value}'.strip() if match[2] else value
        return lines.get(kernel, lines.get('default', self.host('/proc/cmdline').read_text().strip()))

    def regenerate(self):
        """limine-mkinitcpio: every kernel's entry anew, but a kernel it fails to build keeps its old one."""
        for kernel in KERNELS.values():
            if kernel not in self.skip:
                self.cmdlines[kernel] = self.cmdline(kernel) + (f' resume=UUID={UUID}' if self.duplicate else '')
        lines = ['timeout: 5', '', '/+CachyOS', f'comment: machine-id={MACHINE_ID}', '']
        for kernel, cmdline in sorted(self.cmdlines.items()):
            lines += [f'  //{kernel}', f'  comment: kernel-id={kernel}', '  protocol: linux']
            lines += [f'  path: boot():/{MACHINE_ID}/{kernel}/vmlinuz-{kernel}', f'  cmdline: {cmdline}', '']
        lines += ['  //Snapshots', '    ///1 | 2026-11-06', '    protocol: linux']
        lines += ['    cmdline: quiet rw rootflags=subvol=/@/.snapshots/1/snapshot', '']
        lines += ['/Windows Boot Manager', 'protocol: efi', 'path: boot():/EFI/Microsoft/Boot/bootmgfw.efi']
        self.host('/boot/limine.conf').write_text('\n'.join(lines) + '\n')
        self.hooks()

    def hooks(self):
        """CachyOS's boot hooks after limine-mkinitcpio: limine.conf's checksum into the loader where enrolment
        is on, then sbctl's signature where sbctl has keys. A failing hook fails limine-mkinitcpio only when it
        runs last, as the enrolment hook does on a fresh installation; otherwise it is only reported."""
        esp = self.root / self.esp
        default = self.root / 'etc/default/limine'
        if default.is_file() and 'ENABLE_ENROLL_LIMINE_CONFIG=yes' in default.read_text():
            conf = (esp / 'limine.conf').read_bytes()
            checksum = b'stale' if 'enrol' in self.hooks_fail else hashlib.blake2b(conf).hexdigest().encode()
            loader = esp / 'EFI/limine/limine_x64.efi'
            loader.parent.mkdir(parents=True, exist_ok=True)
            loader.write_bytes(b'limine ' + checksum)
        self.signed = (self.root / 'usr/bin/sbctl').is_file() and self.keys and 'sign' not in self.hooks_fail
        return bool(self.hooks_fail) and self.hooks_last

    def sbctl(self, command):
        """sbctl, which may print a warning before its JSON; `status` fails where it cannot read the firmware."""
        if command == ('sbctl', 'status', '--json'):
            if self.status_fails:
                raise subprocess.CalledProcessError(1, command, '', 'no EFI variables')
            return self.noise + json.dumps({'installed': self.keys})
        assert command[:3] == ('sbctl', 'verify', '--json'), command
        with open(self.root / 'run/lock/boot-partition.lock') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError('limine-snapper-sync could replace the loader while it is checked')
        if 'tear' in self.hooks_fail:  # as sbctl 0.18 does with a signed file that is cut short
            raise subprocess.CalledProcessError(2, command, '', 'panic: bytes.Buffer: truncation out of range')
        return self.noise + json.dumps([{'file_name': command[3], 'is_signed': 1}] if self.signed else None)

    def mount_swap(self):
        mountpoint = self.host('/swap')
        if mountpoint.exists():
            assert not any(mountpoint.iterdir()), 'mounting over a folder with files in it'
            mountpoint.rmdir()
        self.store.rename(mountpoint)
        self.mounts['/swap'] = {'source': f'{DEVICE}[/@swap]', 'fstype': 'btrfs', 'fsroot': '/@swap', 'uuid': UUID}

    def unmount_swap(self):
        self.host('/swap').rename(self.store)
        self.host('/swap').mkdir()
        del self.mounts['/swap']

    def make_swap(self, size):
        """@swap mounted at /swap with a switched-on swap file, as someone might have made them by hand."""
        self.subvolumes.append('@swap')
        self.store.mkdir()
        with open(self.store / 'swapfile', 'wb') as handle:
            handle.truncate(size * GIB)
        (self.store / 'swapfile').chmod(0o600)
        self.swapfiles.add('/swap/swapfile')
        self.mount_swap()
        self.swaps['/swap/swapfile'] = 10
        self.write_swaps()

    def boot(self):
        """The default entry's command line, and the resume device and offset systemd gives the kernel."""
        cmdline = self.cmdlines['linux-cachyos']
        offset = re.search(r'resume_offset=(\d+)', cmdline)
        self.host('/proc/cmdline').write_text(cmdline + '\n')
        self.host('/sys/power/resume').write_text('253:0\n' if offset else '0:0\n')
        self.host('/sys/power/resume_offset').write_text(f'{offset[1] if offset else 0}\n')

    def reboot(self):
        """A new boot: the mounts and swaps fstab names, and the default entry's command line."""
        if '/swap' in self.mounts:
            self.unmount_swap()
        self.swaps = {'/dev/zram0': 100}
        fstab = self.host('/etc/fstab').read_text()
        if re.search(r'(?m)^\S+ /swap btrfs ', fstab):
            self.mount_swap()
        if re.search(r'(?m)^/swap/swapfile none swap ', fstab):
            self.swaps['/swap/swapfile'] = 10
        self.write_swaps()
        self.boot()

    def __call__(self, *command):
        self.calls.append(command)
        if self.fail & set(command):
            raise subprocess.CalledProcessError(1, command, '', 'failed')
        match command:
            case ('findmnt', '--json', '--mountpoint', target, *_):
                if target not in self.mounts:
                    raise subprocess.CalledProcessError(1, command)
                return json.dumps({'filesystems': [{'target': target, **self.mounts[target]}]})
            case ('lsblk', *_, device):
                assert device == DEVICE, device
                return f'253:0 {self.device_type}\n'
            case ('btrfs', 'subvolume', 'list', '/'):
                return ''.join(
                    f'ID {256 + i} gen 9 top level 5 path {name}\n' for i, name in enumerate(self.subvolumes)
                )
            case ('mount', '-t', 'btrfs', '-o', 'subvolid=5', device, top):
                assert device == DEVICE, device
                self.top = top
            case ('btrfs', 'subvolume', 'create', path):
                assert self.top and path == f'{self.top}/@swap', path
                self.subvolumes.append('@swap')
                self.store.mkdir()
            case ('mount', '-t', 'btrfs', '-o', 'subvol=/@swap,noatime', spec, '/swap'):
                assert spec == f'UUID={UUID}' and '@swap' in self.subvolumes, spec
                self.mount_swap()
            case ('umount', '/swap'):
                self.unmount_swap()
            case ('umount', top):
                assert top == self.top, top
                self.top = None
            case ('btrfs', 'filesystem', 'mkswapfile', '--size', size, path):
                host = self.host(path)
                assert '/swap' in self.mounts and not host.exists(), path
                with open(host, 'wb') as handle:
                    handle.truncate(4096 if self.partial else int(size.removesuffix('G')) * GIB)
                host.chmod(0o600)
                if self.partial:
                    raise subprocess.CalledProcessError(1, command, '', 'interrupted')
                self.swapfiles.add(path)
            case ('blkid', '-p', '-s', 'TYPE', '-o', 'value', path):
                if path not in self.swapfiles or not self.host(path).exists():
                    raise subprocess.CalledProcessError(2, command)
                return 'swap\n'
            case ('btrfs', 'inspect-internal', 'map-swapfile', '-r', path):
                if path not in self.swapfiles:
                    raise subprocess.CalledProcessError(1, command)
                return f'{OFFSET}\n'
            case ('swapon', '--priority', priority, path):
                self.swaps[path] = int(priority)
                self.write_swaps()
            case ('swapoff', path):
                del self.swaps[path]
                self.write_swaps()
            case ('systemctl', 'daemon-reload'):
                pass
            case ('pacman', '-Qqo', path):
                return KERNELS[path.split('/')[4]] + '\n'
            case ('limine-entry-tool', '--get-cmdline', kernel):
                return 'Reading the configuration\n' + self.cmdline(kernel) + '\n'
            case ('limine-mkinitcpio',):
                self.regenerate()
                if self.hooks_fail and self.hooks_last:
                    raise subprocess.CalledProcessError(3, command, '', 'ERROR: post hook failed (exit code 3)')
            case ('sbctl', *_):
                return self.sbctl(command)
            case _:
                raise AssertionError(f'unexpected command {command}')
        return ''

    def writes(self):
        return [c for c in self.calls if c[0] in WRITES or (len(c) > 2 and c[2] in WRITES)]


class HibernationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.state = Path(directory.name, 'root'), Path(directory.name, 'state')
        self.root.mkdir()
        self.state.mkdir()
        self.machine = FakeMachine(self.root)

    def converge(self, size, apply=True):
        return SCRIPT['converge'](size, self.state, apply, run=self.machine, root=self.root, free=lambda path: 9 * GIB)

    def read(self, name):
        path = self.root / name
        return path.read_text() if path.exists() else None

    def record(self):
        path = self.state / 'hibernation.json'
        return json.loads(path.read_text()) if path.exists() else None

    def resume_in_entries(self):
        entries = SCRIPT['kernel_entries'](self.read('boot/limine.conf'), MACHINE_ID, [])
        self.assertEqual(sorted(title for title, _ in entries), sorted(KERNELS.values()))
        for title, parameters in entries:
            self.assertEqual(SCRIPT['without_resume'](parameters), sorted(BASE.split()), title)
        return {title: SCRIPT['resume_of'](parameters) for title, parameters in entries}

    def assertNothingWritten(self, fstab=FSTAB):
        self.assertEqual(self.machine.writes(), [])
        self.assertEqual(self.read('etc/fstab'), fstab)
        self.assertIsNone(self.read(DROPIN))
        self.assertEqual(list(self.state.iterdir()), [])

    def test_a_fresh_setup_is_checked_made_and_then_left_alone(self):
        changed, notes = self.converge(1, apply=False)
        self.assertTrue(changed)
        self.assertIn('would create the subvolume @swap', notes)
        self.assertIn('would create the 1 GiB swap file /swap/swapfile', notes)
        self.assertNothingWritten()

        changed, notes = self.converge(1)
        self.assertTrue(changed)
        self.assertIn('@swap', self.machine.subvolumes)
        swapfile = (self.root / 'swap/swapfile').stat()
        self.assertEqual((swapfile.st_size, stat.S_IMODE(swapfile.st_mode)), (GIB, 0o600))
        self.assertEqual(self.machine.swaps, {'/dev/zram0': 100, '/swap/swapfile': 10})
        self.assertEqual(self.read('etc/fstab'), FSTAB + '\n' + BLOCK)
        dropin = self.read(DROPIN)
        self.assertTrue(dropin.startswith('# Managed by Shaffy OS (the power role)'))
        self.assertIn(f'KERNEL_CMDLINE[default]+="{" ".join(OURS)}"', dropin)
        self.assertEqual(self.resume_in_entries(), dict.fromkeys(KERNELS.values(), OURS))
        self.assertIn('quiet rw rootflags=subvol=/@/.snapshots/1/snapshot\n', self.read('boot/limine.conf'))
        self.assertEqual(self.record(), {'creating': False, 'filesystem': UUID, 'regenerate': False, 'resume': OURS,
                                         'swap_gib': 1})  # fmt: skip
        copies = list(self.state.glob('hibernation-copies/*/etc/fstab'))
        self.assertEqual([copy.read_text() for copy in copies], [FSTAB])
        self.assertIn('this boot does not resume from /swap/swapfile yet: reboot, then test a hibernation', notes)

        self.machine.calls.clear()
        self.assertEqual(self.converge(1), (False, [notes[-1]]))
        self.assertEqual(self.machine.writes(), [])
        self.machine.reboot()
        self.assertEqual(self.converge(1, apply=False), (False, []))
        self.assertEqual(self.converge(1), (False, []))
        self.assertEqual(self.machine.writes(), [])

    def test_the_installers_replacing_command_line_becomes_an_addition(self):
        # CachyOS's installer writes KERNEL_CMDLINE[default]= , which would replace the drop-in's resume.
        default = '/etc/default/limine'
        installed = f'ESP_PATH="/boot"\nKERNEL_CMDLINE[default]="{BASE}"\nBOOT_ORDER="*, *lts"\n'
        self.machine.host(default).write_text(installed)
        _changed, notes = self.converge(1, apply=False)
        self.assertIn('would change KERNEL_CMDLINE[default]= to += in /etc/default/limine', notes)
        self.assertEqual(self.read(default.lstrip('/')), installed)
        self.converge(1)
        self.assertEqual(self.read(default.lstrip('/')), installed.replace('[default]="', '[default]+="'))
        self.assertEqual(self.resume_in_entries(), dict.fromkeys(KERNELS.values(), OURS))
        copies = list(self.state.glob('hibernation-copies/*/etc/default/limine'))
        self.assertEqual([copy.read_text() for copy in copies], [installed])
        self.assertEqual(self.converge(1)[0], False)

    def test_an_unsupported_machine_is_refused_before_anything_is_written(self):
        def append(name, text):
            return lambda machine: machine.host(name).write_text(machine.host(name).read_text() + text)

        default = '/etc/default/limine'
        cases = {
            '/ is ext4, not Btrfs': lambda machine: machine.mounts['/'].update(fstype='ext4'),
            '/usr/bin/limine-entry-tool is missing': lambda machine: machine.host(
                '/usr/bin/limine-entry-tool'
            ).unlink(),
            'HOOKS lack systemd and sd-encrypt': lambda machine: machine.host('/etc/mkinitcpio.conf').write_text(
                'HOOKS=(base udev autodetect block encrypt filesystems)\n'
            ),
            'ENABLE_UKI=yes': append(default, 'ENABLE_UKI=yes\n'),
            'no hook in /etc/boot/hooks/pre.d/ runs limine-reset-enroll': lambda machine: (
                append(default, 'ENABLE_ENROLL_LIMINE_CONFIG=yes\n')(machine),
                machine.host(BOOT_HOOKS[0]).unlink(),
            ),
            'no hook in /etc/boot/hooks/post.d/ runs limine-enroll-config': lambda machine: (
                append(default, 'ENABLE_ENROLL_LIMINE_CONFIG=yes\n')(machine),
                machine.host(BOOT_HOOKS[1]).rename(machine.host(BOOT_HOOKS[1] + '.disabled')),
            ),
            # Another file sets the default command line too, so += would add its settings to the boot.
            '/etc/default/limine sets KERNEL_CMDLINE[default]= , which replaces what drop-ins add': lambda machine: (
                machine.host(default).write_text(f'ESP_PATH="/boot"\nKERNEL_CMDLINE[default]="{BASE}"\n'),
                machine.host('/etc/limine-entry-tool.d/50-extra.conf').write_text(
                    'KERNEL_CMDLINE[default]+="nomodeset"\n'
                ),
            ),
            'nothing in /etc/default/limine or a drop-in sets KERNEL_CMDLINE[default]': lambda machine: machine.host(
                default
            ).write_text('ESP_PATH="/boot"\n'),
            'spans several devices': lambda machine: machine.host(f'/sys/fs/btrfs/{UUID}/devices/dm-1').touch(),
            'no limine.conf on the EFI system partition (/boot)': lambda machine: machine.host(
                '/boot/limine.conf'
            ).unlink(),
            'no limine.conf on the EFI system partition (not found)': lambda machine: (
                machine.host(default).write_text(f'KERNEL_CMDLINE[default]+="{BASE}"\n'),
                machine.mounts['/boot'].update(fstype='ext4'),
            ),
            'no kernel package is installed': lambda machine: shutil.rmtree(machine.host('/usr/lib/modules')),
            '/etc/snapper/configs/swap takes snapshots of /swap': lambda machine: machine.host(
                '/etc/snapper/configs/swap'
            ).write_text('SUBVOLUME="/swap"\n'),
            '/swap is not mounted and is not an empty folder': lambda machine: (
                machine.host('/swap').mkdir(),
                machine.host('/swap/notes').touch(),
            ),
            '/swap is not mounted and is not an empty folder ': lambda machine: machine.host('/swap').symlink_to('run'),
            '/swap is mounted from /dev/vdb1, not from the subvolume @swap': lambda machine: machine.mounts.update(
                {'/swap': {'source': '/dev/vdb1', 'fstype': 'btrfs', 'fsroot': '/@swap', 'uuid': 'other'}}
            ),
        }
        for message, change in cases.items():
            with self.subTest(message):
                self.setUp()
                change(self.machine)
                with self.assertRaisesRegex(RuntimeError, re.escape(message.strip())):
                    self.converge(1)
                self.assertNothingWritten()

    def test_a_resume_or_swap_configured_elsewhere_is_named_and_refused(self):
        other = 'KERNEL_CMDLINE[default]+="resume=/dev/vda2"\n'
        cases = {
            '/etc/limine-entry-tool.d/50-resume.conf sets resume= or resume_offset=': (
                '/etc/limine-entry-tool.d/50-resume.conf',
                other,
            ),
            '/etc/default/limine sets resume= or resume_offset=': (
                '/etc/default/limine',
                f'ESP_PATH="/boot"\nKERNEL_CMDLINE[default]+="{BASE} resume_offset=1"\n',
            ),
            f'/{DROPIN} sets resume= or resume_offset=': (f'/{DROPIN}', other),
            '/etc/kernel/cmdline sets resume= or resume_offset=': ('/etc/kernel/cmdline', f'{BASE} resume=/dev/vda2\n'),
            'the running boot has resume=/dev/vda2 (/proc/cmdline), which is not /swap/swapfile': (
                '/proc/cmdline',
                f'{BASE} resume=/dev/vda2\n',
            ),
            '/etc/fstab switches on /swap/swapfile': ('/etc/fstab', FSTAB + '/swap/swapfile none swap defaults 0 0\n'),
        }
        for message, (name, text) in cases.items():
            with self.subTest(message):
                self.setUp()
                self.machine.host(name).parent.mkdir(parents=True, exist_ok=True)
                self.machine.host(name).write_text(text)
                with self.assertRaisesRegex(RuntimeError, re.escape(message)):
                    self.converge(1)
                self.assertEqual(self.read(name.lstrip('/')), text)
                self.machine.host(name).write_text(FSTAB) if name == '/etc/fstab' else self.machine.host(name).unlink()
                self.assertNothingWritten()

    def test_a_boot_that_resumes_from_elsewhere_is_never_taken_for_ours(self):
        self.converge(1)
        self.machine.reboot()
        self.assertFalse(self.converge(1)[0])
        for name, value in {'resume': '8:2\n', 'resume_offset': '1\n'}.items():
            with self.subTest(name):
                file = self.machine.host(f'/sys/power/{name}')
                ours = file.read_text()
                file.write_text(value)
                with self.assertRaisesRegex(RuntimeError, 'the running boot has resume='):
                    self.converge(1)
                file.write_text(ours)

    def test_a_disk_that_is_not_encrypted_needs_no_hook_to_unlock_it(self):
        self.machine.device_type = 'part'
        config = self.machine.host('/etc/mkinitcpio.conf')
        config.write_text('HOOKS=(base udev autodetect block filesystems)\n')
        with self.assertRaisesRegex(RuntimeError, 'HOOKS lack systemd:'):
            self.converge(1)
        config.write_text('HOOKS=(base systemd autodetect block filesystems)\n')
        self.assertTrue(self.converge(1)[0])

    def test_a_swap_set_up_by_hand_is_handed_over_and_adopted(self):
        machine = self.machine
        machine.make_swap(1)
        theirs = machine.host('/etc/limine-entry-tool.d/90-other-resume.conf')
        theirs.write_text(f'# Set up by hand.\nKERNEL_CMDLINE[default]+="resume={DEVICE} resume_offset={OFFSET}"\n')
        lines = f'UUID={UUID} /swap btrfs subvol=/@swap,noatime 0 0\n/swap/swapfile none swap defaults,pri=10 0 0\n'
        fstab = FSTAB + '\n# BEGIN by hand\n' + lines + '# END by hand\n'
        machine.host('/etc/fstab').write_text(fstab)
        machine.regenerate()
        machine.boot()
        inode = machine.host('/swap/swapfile').stat().st_ino
        machine.calls.clear()
        with self.assertRaises(RuntimeError) as refusal:
            self.converge(1)
        message = str(refusal.exception)
        for place in (
            '/etc/limine-entry-tool.d/90-other-resume.conf sets resume= or resume_offset=',
            '/etc/fstab mounts /swap',
            '/etc/fstab switches on /swap/swapfile',
            'To hand it over, delete those lines and files, keep /swap mounted and its swap file on',
        ):
            self.assertIn(place, message)
        self.assertNotIn('/proc/cmdline', message)  # the running boot resumes from the very same file
        self.assertNothingWritten(fstab=fstab)

        theirs.unlink()
        machine.host('/etc/fstab').write_text(FSTAB)
        changed, notes = self.converge(1, apply=False)
        self.assertEqual(notes[0], 'would adopt /swap/swapfile')
        changed, notes = self.converge(1)
        self.assertTrue(changed)
        self.assertFalse([c for c in machine.calls if 'mkswapfile' in c or 'create' in c])
        self.assertEqual(machine.host('/swap/swapfile').stat().st_ino, inode)
        self.assertEqual(self.record()['filesystem'], UUID)
        self.assertEqual(self.read('etc/fstab'), FSTAB + '\n' + BLOCK)
        self.assertEqual(self.resume_in_entries(), dict.fromkeys(KERNELS.values(), OURS))
        self.assertEqual(notes, [])  # no reboot is needed: this boot already resumes from the file

    def test_a_swap_file_of_another_size_is_refused(self):
        self.machine.make_swap(2)
        self.machine.calls.clear()
        with self.assertRaisesRegex(RuntimeError, 'has 2 GiB, not power.hibernation.swap_gib 1, and an active swap'):
            self.converge(1)
        self.assertNothingWritten()
        self.assertEqual(self.machine.host('/swap/swapfile').stat().st_size, 2 * GIB)

    def test_a_file_that_is_no_swap_file_of_ours_is_refused(self):
        def link(machine):
            machine.host('/swap/swapfile').unlink()
            machine.host('/swap/swapfile').symlink_to('/dev/null')

        cases = {
            'is no swap file that Btrfs can resume from': lambda machine: machine.swapfiles.clear(),
            'is not a regular file': link,
            f'belongs to uid {os.geteuid()}, not root': lambda machine: mock.patch(
                'os.geteuid', return_value=os.geteuid() + 1
            ).start(),
        }
        for mounted in (True, False):
            for message, change in cases.items():
                if change is link and not mounted:
                    continue  # refused as well, but /swap stays mounted; the next apply says the same
                with self.subTest(message, mounted=mounted):
                    self.setUp()
                    self.machine.make_swap(1)
                    change(self.machine)
                    if not mounted:
                        self.machine.reboot()
                    before = self.machine.host('/swap/swapfile' if mounted else '.subvolume-swap/swapfile').lstat()
                    self.machine.calls.clear()
                    with self.assertRaisesRegex(RuntimeError, message):
                        self.converge(1)
                    mock.patch.stopall()
                    self.assertEqual('/swap' in self.machine.mounts, mounted)  # looked into and unmounted again
                    file = self.machine.host('/swap/swapfile' if mounted else '.subvolume-swap/swapfile')
                    self.assertEqual(file.lstat(), before)
                    self.assertEqual(self.read('etc/fstab'), FSTAB)
                    self.assertIsNone(self.record())

    def test_a_disk_without_room_is_refused_before_the_subvolume_is_made(self):
        for size, refused in ((6, True), (5, False)):
            with self.subTest(size=size):
                self.setUp()
                if refused:
                    with self.assertRaisesRegex(RuntimeError, '/ has 9.0 GiB free; a 6 GiB swap file needs 10'):
                        self.converge(size)
                    self.assertNothingWritten()
                else:
                    self.assertTrue(self.converge(size)[0])

    def test_the_record_of_another_filesystem_is_refused(self):
        self.converge(1)
        record = {**self.record(), 'filesystem': 'other'}
        (self.state / 'hibernation.json').write_text(json.dumps(record))
        self.machine.calls.clear()
        with self.assertRaisesRegex(RuntimeError, 'records another filesystem than the one of /'):
            self.converge(1)
        self.assertEqual((self.machine.writes(), self.record()), ([], record))

    def test_a_check_with_an_unfinished_or_readable_swap_file_changes_nothing(self):
        self.machine.partial = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.converge(1)
        self.machine.partial = False
        file = self.machine.host('/swap/swapfile')
        for expected in (
            'would remove the unfinished /swap/swapfile',
            'would make /swap/swapfile readable by root only',
        ):
            before = {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
            mode = file.stat().st_mode
            self.machine.calls.clear()
            changed, notes = self.converge(1, apply=False)
            self.assertTrue(changed)
            self.assertIn(expected, notes)
            self.assertEqual(self.machine.writes(), [])
            self.assertEqual({path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}, before)
            self.assertEqual(file.stat().st_mode, mode)
            self.converge(1)
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            file.chmod(0o644)

    def test_the_boot_partition_is_found_without_a_setting(self):
        default = self.machine.host('/etc/default/limine')
        default.write_text(default.read_text().replace('ESP_PATH="/boot"\n', ''))
        self.assertTrue(self.converge(1)[0])
        self.assertEqual(self.resume_in_entries(), dict.fromkeys(KERNELS.values(), OURS))

    def test_a_swap_file_smaller_than_the_memory_is_noted(self):
        self.machine.host('/proc/meminfo').write_text(f'MemTotal:        {2 * 1024**2} kB\n')
        note = '/swap/swapfile (1 GiB) is smaller than the memory (2.0 GiB)'
        self.assertIn(note, self.converge(1)[1])
        self.assertNotIn(note, self.converge(None)[1])
        self.setUp()
        self.assertFalse([line for line in self.converge(1)[1] if 'smaller than the memory' in line])

    def test_a_setting_that_overrides_the_drop_in_later_is_named(self):
        self.converge(1)
        default = self.machine.host('/etc/default/limine')
        default.write_text(f'KERNEL_CMDLINE[default]+="{BASE}"\nKERNEL_CMDLINE[linux-cachyos-lts]="{BASE}"\n')
        with self.assertRaisesRegex(RuntimeError, f'linux-cachyos-lts gives no resume, not {" ".join(OURS)}: another'):
            self.converge(1)

    def test_malformed_markers_in_fstab_are_refused_by_both_directions(self):
        begin, end = BLOCK.splitlines(keepends=True)[0], BLOCK.splitlines(keepends=True)[-1]
        for text in (begin, end, end + begin, BLOCK + BLOCK):
            self.machine.host('/etc/fstab').write_text(FSTAB + text)
            for size in (1, None):
                with self.subTest(text, size=size), self.assertRaisesRegex(RuntimeError, 'are malformed'):
                    self.converge(size)
                self.assertNothingWritten(fstab=FSTAB + text)

    def test_what_a_run_changes_is_copied_and_systemd_and_the_mounts_are_left_in_order(self):
        self.machine.host('/etc/fstab').write_text(FSTAB + BLOCK + '# after\n')
        self.machine.calls.clear()
        self.converge(1)
        self.assertNotIn(('systemctl', 'daemon-reload'), self.machine.calls)  # the block was right already
        self.assertIsNone(self.machine.top)
        self.assertEqual(list((self.root / 'run').glob('shaffy-btrfs-*')), [])
        shutil.rmtree(self.state / 'hibernation-copies')
        dropin, conf = self.read(DROPIN), self.read('boot/limine.conf')
        self.converge(None)
        self.assertEqual(self.read('etc/fstab'), FSTAB + '# after\n')
        self.assertIn(('systemctl', 'daemon-reload'), self.machine.calls)
        [copies] = (self.state / 'hibernation-copies').iterdir()
        self.assertEqual(stat.S_IMODE(copies.stat().st_mode), 0o700)
        for name, text in {'etc/fstab': FSTAB + BLOCK + '# after\n', DROPIN: dropin, 'boot/limine.conf': conf}.items():
            self.assertEqual((copies / name).read_text(), text, name)

    def test_a_drop_in_of_someone_else_is_never_removed(self):
        self.machine.host(f'/{DROPIN}').write_text('KERNEL_CMDLINE[default]+="nomodeset"\n')
        self.assertEqual(self.converge(None), (False, []))
        self.assertIsNotNone(self.read(DROPIN))

    def test_the_command_checks_by_default_and_refuses_a_size_below_one(self):
        calls = []

        def converge(*arguments):
            calls.append(arguments)
            return True, ['would mount']

        main = SCRIPT['main']
        with mock.patch.dict(main.__globals__, converge=converge), contextlib.redirect_stdout(io.StringIO()) as out:
            for arguments in ([], ['--check', '--swap-gib', '1'], ['--apply', '--swap-gib', '2', '--state-dir', '/s']):
                self.assertEqual(main(arguments), 0)
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                main(['--swap-gib', '0'])
        state = Path('/var/lib/shaffy')
        self.assertEqual(calls, [(None, state, False), (1, state, False), (2, Path('/s'), True)])
        self.assertEqual(out.getvalue(), 'note: would mount\nchanged: 1\n' * 3)
        self.assertIn('--swap-gib must be at least 1', err.getvalue())

    def test_an_interrupted_regeneration_finishes_on_the_next_run(self):
        self.machine.fail = {'limine-mkinitcpio'}
        with self.assertRaises(subprocess.CalledProcessError):
            self.converge(1)
        self.assertTrue(self.record()['regenerate'])
        self.assertIsNotNone(self.read(DROPIN))
        self.machine.fail = set()
        self.machine.calls.clear()
        self.assertTrue(self.converge(1)[0])
        self.assertIn(('limine-mkinitcpio',), self.machine.calls)
        self.assertFalse(self.record()['regenerate'])
        self.assertEqual(self.resume_in_entries(), dict.fromkeys(KERNELS.values(), OURS))
        self.machine.calls.clear()
        self.assertFalse(self.converge(1)[0])
        self.assertEqual(self.machine.writes(), [])

    def test_the_loader_must_start_the_regenerated_entries(self):
        # CachyOS's hooks only warn when they fail to enrol limine.conf in the loader or to sign it.
        self.machine.host('/etc/default/limine').write_text(
            self.read('etc/default/limine') + 'ENABLE_ENROLL_LIMINE_CONFIG=yes\n'
        )
        self.machine.host('/usr/bin/sbctl').write_text('')
        for last in (True, False):
            for failing, problem in (
                ('enrol', '/boot/EFI/limine/limine_x64.efi does not hold the checksum of /boot/limine.conf'),
                ('sign', "/boot/EFI/limine/limine_x64.efi is not signed with sbctl's keys"),
                ('tear', "/boot/EFI/limine/limine_x64.efi is not signed with sbctl's keys"),
            ):
                with self.subTest(failing=failing, last=last):
                    self.machine.hooks_fail, self.machine.hooks_last = {failing}, last
                    with self.assertRaisesRegex(RuntimeError, re.escape(problem) + '.*Do not restart'):
                        self.converge(1)
                    self.assertTrue(self.record()['regenerate'])
        self.machine.hooks_fail = set()
        self.assertTrue(self.converge(1)[0])  # the next apply regenerates and checks again
        self.assertFalse(self.record()['regenerate'])
        self.assertIn(('sbctl', 'verify', '--json', '/boot/EFI/limine/limine_x64.efi'), self.machine.calls)
        self.assertTrue((self.root / 'run/lock/boot-partition.lock').is_file())

    def test_an_sbctl_that_cannot_answer_leaves_no_unsigned_loader(self):
        for enrolled, keys in ((True, True), (True, False), (False, True)):
            with self.subTest(enrolled=enrolled, keys=keys):
                self.setUp()
                if enrolled:
                    self.machine.host('/etc/default/limine').write_text(
                        self.read('etc/default/limine') + 'ENABLE_ENROLL_LIMINE_CONFIG=yes\n'
                    )
                self.machine.host('/usr/bin/sbctl').write_text('')
                loader = self.root / 'boot/EFI/limine/limine_x64.efi'
                loader.parent.mkdir(parents=True, exist_ok=True)
                loader.write_bytes(b'limine')
                if keys:
                    (self.root / 'var/lib/sbctl/keys').mkdir(parents=True)
                self.machine.status_fails, self.machine.hooks_fail, self.machine.hooks_last = True, {'sign'}, False
                with self.assertRaisesRegex(RuntimeError, "not signed with sbctl's keys.*Do not restart"):
                    self.converge(1)
                self.assertTrue(self.record()['regenerate'])
                self.machine.status_fails, self.machine.hooks_fail = False, set()
                self.assertTrue(self.converge(1)[0])  # the next apply rebuilds, and the hooks sign
                self.assertTrue(self.machine.signed)

    def test_a_machine_without_sbctl_or_without_its_keys_needs_no_signature(self):
        for sbctl in (True, False):
            for enrolled in (True, False):
                with self.subTest(sbctl=sbctl, enrolled=enrolled):
                    self.setUp()
                    if enrolled:
                        self.machine.host('/etc/default/limine').write_text(
                            self.read('etc/default/limine') + 'ENABLE_ENROLL_LIMINE_CONFIG=yes\n'
                        )
                    self.machine.host('/usr/bin/sbctl').write_text('')
                    self.machine.keys = False
                    if not sbctl:
                        (self.root / 'usr/bin/sbctl').unlink()
                    self.assertTrue(self.converge(1)[0])
                    self.assertFalse(self.record()['regenerate'])
                    self.assertNotIn(('sbctl', 'verify'), [call[:2] for call in self.machine.calls])

    def test_without_sbctl_keys_the_loader_needs_no_signature(self):
        self.machine.host('/usr/bin/sbctl').write_text('')
        self.machine.keys = False
        self.assertTrue(self.converge(1)[0])
        self.assertEqual([c for c in self.machine.calls if c[0] == 'sbctl'], [('sbctl', 'status', '--json')])

    def test_the_loader_check_asks_only_for_what_this_machine_uses(self):
        conf, loader = '/boot/limine.conf', '/boot/EFI/limine/limine_x64.efi'
        checksum = hashlib.blake2b(b'timeout: 5').hexdigest()
        other, signed = 'does not hold the checksum', 'is not signed'

        def problems(enrolled, keys, verify, held=checksum, missing=None):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                files = {conf: 'timeout: 5', loader: f'limine {held}', '/usr/bin/sbctl': ''}
                for name, text in files.items():
                    if name != missing:
                        (root / name.lstrip('/')).parent.mkdir(parents=True, exist_ok=True)
                        (root / name.lstrip('/')).write_text(text)
                answers = {'status': {'installed': keys}, 'verify': verify}
                return SCRIPT['loader_problems'](
                    lambda name: root / name.lstrip('/'),
                    lambda *command: json.dumps(answers[command[1]]),
                    conf,
                    enrolled,
                )

        good = [{'file_name': loader, 'is_signed': 1}]
        cases = {
            'neither, whatever the loader holds': ((False, False, None, 'stale'), []),
            'enrolled': ((True, False, None), []),
            'enrolled, with a stale checksum': ((True, False, None, 'stale'), [other]),
            'signed': ((False, True, good, 'stale'), []),
            'unsigned': ((False, True, [{'file_name': loader, 'is_signed': 0}]), [signed]),
            'another file is signed': ((False, True, [{'file_name': '/boot/other.efi', 'is_signed': 1}]), [signed]),
            'both are wrong': ((True, True, None, 'stale'), [other, signed]),
            'no loader': ((True, True, good, checksum, loader), [f'{loader} is missing']),
            'no limine.conf': ((True, True, good, checksum, conf), [f'{conf} is missing']),
        }
        for name, (arguments, expected) in cases.items():
            with self.subTest(name):
                found = problems(*arguments)
                self.assertEqual(len(found), len(expected), found)
                for problem, words in zip(found, expected, strict=True):
                    self.assertIn(words, problem)

    def test_the_answer_of_sbctl_is_found_between_its_messages(self):
        read = SCRIPT['sbctl_json']
        for output, answer in {
            '{"installed": true}': {'installed': True},
            'no such file\n{\n  "installed": true\n}\ndone\n': {'installed': True},
            '[warning] the ESP is not mounted\n[{"is_signed": 1}]\n': [{'is_signed': 1}],
            'null\n': None,
            ' \n': None,
        }.items():
            with self.subTest(output):
                self.assertEqual(read(lambda *command, output=output: output, 'status'), answer)
        with self.assertRaisesRegex(RuntimeError, 'sbctl verify --json printed no JSON:\npermission denied'):
            read(lambda *command: 'permission denied\n', 'verify', '--json')

    def test_only_the_file_the_limine_tools_read_it_from_turns_enrolment_on(self):
        self.machine.host('/etc/limine-entry-tool.d/50-extra.conf').write_text(
            'ENABLE_ENROLL_LIMINE_CONFIG=yes\nTARGET_OS_NAME="Drop-in"\nBOOT_ORDER="lts"\n'
        )
        settings = SCRIPT['limine_settings'](self.machine.host)
        self.assertNotIn('ENABLE_ENROLL_LIMINE_CONFIG', settings)
        self.assertEqual((settings['TARGET_OS_NAME'], settings['BOOT_ORDER']), ('Drop-in', '*, *lts'))
        default = self.machine.host('/etc/default/limine')
        default.write_text(default.read_text() + 'ENABLE_ENROLL_LIMINE_CONFIG=yes\n')
        self.assertEqual(SCRIPT['limine_settings'](self.machine.host)['ENABLE_ENROLL_LIMINE_CONFIG'], 'yes')

    def test_a_boot_hook_counts_when_it_runs_and_a_link_by_its_target(self):
        missing = SCRIPT['missing_boot_hooks']
        self.assertEqual(missing(self.machine.host), [])
        hook = self.machine.host(BOOT_HOOKS[0])
        hook.chmod(0o644)
        self.assertEqual(missing(self.machine.host), ['no hook in /etc/boot/hooks/pre.d/ runs limine-reset-enroll'])
        hook.unlink()
        tool = self.machine.host('/usr/bin/limine-reset-enroll')
        tool.write_text('#!/bin/sh\n')
        tool.chmod(0o755)
        hook.with_name('10-reset').symlink_to(tool)
        self.assertEqual(missing(self.machine.host), [])

    def test_an_interrupted_swap_file_is_made_again(self):
        self.machine.partial = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.converge(1)
        self.assertTrue(self.record()['creating'])
        self.machine.partial = False
        changed, _notes = self.converge(1)
        self.assertTrue(changed)
        self.assertEqual(self.machine.host('/swap/swapfile').stat().st_size, GIB)
        self.assertFalse(self.record()['creating'])
        self.assertIn('/swap/swapfile', self.machine.swaps)

    def test_an_unfinished_swap_file_makes_room_for_the_whole_one(self):
        self.machine.partial = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.converge(2)
        file = self.machine.host('/swap/swapfile')
        os.truncate(file, 2 * GIB)  # mkswapfile had taken its space, and only the signature was missing
        self.machine.partial = False

        def with_free(gib):  # also after the removal: Btrfs counts what it frees at its next commit
            return SCRIPT['converge'](
                2, self.state, True, run=self.machine, root=self.root, free=lambda path: gib * GIB
            )

        with self.assertRaisesRegex(RuntimeError, '/ has 5.0 GiB free; a 2 GiB swap file needs 6'):
            with_free(3)
        self.assertTrue(file.exists())
        self.assertTrue(with_free(4)[0])
        self.assertFalse(self.record()['creating'])
        self.assertIn('/swap/swapfile', self.machine.swaps)

    def test_an_unfinished_swap_file_that_is_switched_on_is_never_removed(self):
        self.machine.partial = True
        with self.assertRaises(subprocess.CalledProcessError):
            self.converge(1)
        self.machine.swaps['/swap/swapfile'] = -2
        self.machine.write_swaps()
        with self.assertRaisesRegex(RuntimeError, 'unfinished but switched on'):
            self.converge(1)
        self.assertEqual(self.machine.host('/swap/swapfile').stat().st_size, 4096)

    def test_the_regenerated_entries_are_read_back(self):
        for change, message in (
            (lambda machine: machine.skip.add('linux-cachyos-lts'), 'linux-cachyos-lts has no resume'),
            (
                lambda machine: (
                    machine.host('/etc/machine-id').write_text('f' * 32 + '\n'),
                    machine.host('/etc/os-release').write_text('NAME="Another"\n'),
                ),
                'no kernel entry of this machine in /boot/limine.conf',
            ),
            (lambda machine: setattr(machine, 'duplicate', True), f'linux-cachyos has resume=UUID={UUID} resume=UUID'),
        ):
            with self.subTest(message):
                self.setUp()
                change(self.machine)
                with self.assertRaisesRegex(RuntimeError, re.escape(message)):
                    self.converge(1)
                self.assertTrue(self.record()['regenerate'])

    def test_a_drop_in_that_misses_a_kernel_is_put_back_before_regenerating(self):
        default = self.machine.host('/etc/default/limine')
        default.write_text(default.read_text() + f'KERNEL_CMDLINE[linux-cachyos-lts]="{BASE}"\n')
        with self.assertRaisesRegex(RuntimeError, 'limine-entry-tool --get-cmdline linux-cachyos-lts gives'):
            self.converge(1)
        self.assertIsNone(self.read(DROPIN))
        self.assertNotIn(('limine-mkinitcpio',), self.machine.calls)
        self.assertFalse(self.record()['regenerate'])

    def test_removing_the_setting_undoes_the_boot_and_fstab_but_keeps_the_swap_file(self):
        self.converge(1)
        self.machine.reboot()
        self.machine.calls.clear()
        changed, notes = self.converge(None, apply=False)
        self.assertTrue(changed)
        self.assertIn('would switch off /swap/swapfile', notes)
        self.assertEqual(self.machine.writes(), [])

        changed, notes = self.converge(None)
        self.assertTrue(changed)
        self.assertIsNone(self.read(DROPIN))
        self.assertEqual(self.resume_in_entries(), {kernel: [] for kernel in KERNELS.values()})
        self.assertEqual(self.read('etc/fstab'), FSTAB)
        self.assertEqual(self.machine.swaps, {'/dev/zram0': 100})
        self.assertIsNone(self.record())
        self.assertEqual(self.machine.host('/swap/swapfile').stat().st_size, GIB)
        self.assertIn('@swap', self.machine.subvolumes)
        self.assertIn('/swap/swapfile and the subvolume @swap stay', notes[-1])

        self.machine.calls.clear()
        self.assertEqual(self.converge(None), (False, []))
        self.assertEqual(self.machine.calls, [])

    def test_a_check_changes_nothing_whatever_is_missing_or_too_much(self):
        def held():
            paths = [p for folder in (self.root, self.state) for p in folder.rglob('*')]
            return {p: (p.stat().st_mtime_ns, p.stat().st_mode, p.stat().st_size) for p in paths}

        conf = self.machine.host('/boot/limine.conf')
        for name, change in {
            'nothing': lambda: None,
            'the drop-in': self.machine.host(f'/{DROPIN}').unlink,
            'the entries': lambda: conf.write_text(conf.read_text().replace(f' resume_offset={OFFSET}', '')),
            'the fstab block': lambda: self.machine.host('/etc/fstab').write_text(FSTAB),
            'the record': (self.state / 'hibernation.json').unlink,
        }.items():
            self.converge(1)
            change()
            for size in (1, None):
                with self.subTest(name, size=size):
                    self.machine.calls.clear()
                    before = held()
                    changed, notes = self.converge(size, apply=False)
                    self.assertEqual(changed, size is None or name != 'nothing')
                    self.assertEqual(changed, any(note.startswith('would ') for note in notes), notes)
                    self.assertEqual((held(), self.machine.writes()), (before, []))

    def test_what_is_left_is_removed_without_a_record(self):
        for name, change in {
            'both': lambda: None,
            'the drop-in alone': lambda: self.machine.host('/etc/fstab').write_text(FSTAB),
            'the fstab block alone': self.machine.host(f'/{DROPIN}').unlink,
        }.items():
            with self.subTest(name):
                self.converge(1)
                (self.state / 'hibernation.json').unlink()
                change()
                self.assertTrue(self.converge(None)[0])
                self.assertIsNone(self.read(DROPIN))
                self.assertEqual(self.read('etc/fstab'), FSTAB)
                self.assertFalse((self.state / 'hibernation.json').exists())

    def test_systemd_reads_fstab_again_when_the_swap_is_added(self):
        self.converge(1)
        self.assertIn(('systemctl', 'daemon-reload'), self.machine.calls)

    def test_a_swap_file_that_btrfs_makes_wrong_is_an_error_and_stays_unfinished(self):
        def run(*command):
            result = self.machine(*command)
            if 'mkswapfile' in command:
                os.truncate(self.machine.host('/swap/swapfile'), GIB // 2)
            return result

        with self.assertRaisesRegex(RuntimeError, 'mkswapfile made no usable 1 GiB /swap/swapfile'):
            SCRIPT['converge'](1, self.state, True, run=run, root=self.root, free=lambda path: 9 * GIB)
        self.assertTrue(self.record()['creating'])
        self.assertNotIn('/swap/swapfile', self.machine.swaps)

    def test_without_the_setting_or_anything_owned_nothing_is_done(self):
        self.assertEqual(self.converge(None, apply=False), (False, []))
        self.assertEqual(self.converge(None), (False, []))
        self.assertEqual(self.machine.calls, [])

    def test_the_kept_swap_file_is_taken_up_again(self):
        self.converge(1)
        self.converge(None)
        self.machine.reboot()
        self.assertNotIn('/swap', self.machine.mounts)
        _changed, notes = self.converge(1, apply=False)
        self.assertIn('would mount the existing subvolume @swap at /swap and adopt its swap file', notes)
        self.machine.calls.clear()
        self.assertTrue(self.converge(1)[0])
        self.assertFalse([c for c in self.machine.calls if 'mkswapfile' in c])
        self.assertEqual(self.resume_in_entries(), dict.fromkeys(KERNELS.values(), OURS))
        self.assertEqual(self.read('etc/fstab'), FSTAB + '\n' + BLOCK)

    def test_an_os_entry_without_a_machine_id_is_found_by_its_title(self):
        conf = (
            '/+CachyOS\n  //linux-cachyos\n  protocol: linux\n  kernel_cmdline: rw quiet\n'
            '/Other\n  //x\n  protocol: linux\n'
        )
        self.assertEqual(SCRIPT['kernel_entries'](conf, MACHINE_ID, ['CachyOS']), [('linux-cachyos', ['rw', 'quiet'])])


if __name__ == '__main__':
    unittest.main()
