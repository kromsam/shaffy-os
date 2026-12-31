"""Secure Boot setup against a fake CachyOS in a temporary root: Limine with CachyOS's entry tool and
boot hooks, and sbctl and the firmware's key store, whose commands act on the files there."""

import base64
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
import ssl
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT

SCRIPT = runpy.run_path(str(ROOT / 'scripts/configure-secure-boot.py'))
HIBERNATION = runpy.run_path(str(ROOT / 'scripts/configure-hibernation.py'))
SecureBoot = SCRIPT['SecureBoot']
MACHINE_ID = '0123456789abcdef0123456789abcdef'
GUID = '01234567-89ab-cdef-0123-456789abcdef'  # another vendor's variables
EFI_GLOBAL = SCRIPT['EFI_GLOBAL']
KERNEL = 'linux-cachyos'
DEFAULTS = 'ESP_PATH="/boot"\nKERNEL_CMDLINE[default]+="quiet splash rw rootflags=subvol=/@"\n'
# The loader as limine-install deploys it: an empty slot, after its marker, for the configuration's checksum.
LOADER = b'MZ limine 12 ++CONFIG_B2SUM_SIGNATURE++' + b'0' * 128 + b']'
SIGNATURE = b'|signed with '
MICROSOFT = {
    'KEK': ['Microsoft Corporation KEK CA 2011', 'Microsoft Corporation KEK 2K CA 2023'],
    'DB': ['Microsoft Windows Production PCA 2011', 'Microsoft UEFI CA 2023', 'Microsoft Option ROM UEFI CA 2023'],
}
VENDOR = {'PK': ['Vendor Platform Key'], 'KEK': ['Vendor KEK'], 'DB': ['Vendor DB']}
WRITES = ('create-keys', 'enroll-keys', 'sign', 'limine-mkinitcpio', 'limine-reset-enroll', 'limine-enroll-config')
# What this tool must never ask sbctl or the machine for.
FORBIDDEN = (
    '--firmware-builtin',
    '-f',
    '--yes-this-might-brick-my-machine',
    '--ignore-immutable',
    '--append',
    '--partial',
    'reset',
    'rotate-keys',
    'remove-file',
    'reboot',
    'tpm2_clear',
    'chattr',
)


def b2(data):
    return hashlib.blake2b(data).hexdigest()


class FakeMachine:
    """A fresh CachyOS installation in `root`, its firmware in Setup Mode; called as the script's runner,
    it acts on it."""

    def __init__(self, root, windows=False, fwupd=False):
        self.root, self.calls, self.windows = root, [], windows
        self.mounts = {'/': {'fstype': 'btrfs', 'fsroot': '/@'}, '/boot': {'fstype': 'vfat', 'fsroot': '/'}}
        self.version, self.fail_enrol, self.option_rom = 'Limine 12.9.6', False, False
        self.firmware = {'PK': [], 'KEK': [], 'DB': []}
        self.database = []
        self.hook_before_keys = None
        files = {
            'etc/default/limine': DEFAULTS,
            'etc/limine-entry-tool.conf': '#ENABLE_ENROLL_LIMINE_CONFIG=no\nENABLE_VERIFICATION=yes\nENABLE_UKI=no\n',
            'etc/mkinitcpio.conf': 'HOOKS=(base systemd autodetect microcode kms modconf block keyboard '
            'sd-vconsole plymouth sd-encrypt filesystems)\n',
            'etc/boot/hooks/pre.d/10-limine-reset-enroll': '#!/bin/sh\n',
            'etc/boot/hooks/post.d/89-warn-missing-file-hashes': '#!/bin/sh\n',
            'etc/boot/hooks/post.d/90-limine-enroll-config': '#!/bin/sh\n',
            'etc/boot/hooks/post.d/91-example-esp-set-ro.disabled': '#!/bin/sh\n',
            'sys/kernel/security/lockdown': '[none] integrity confidentiality\n',
            'sys/power/resume': '0:0\n',
            'sys/power/resume_offset': '0\n',
            'sys/power/disk': '[platform] shutdown reboot suspend test_resume\n',
            **{f'usr/bin/{tool}': '' for tool in SCRIPT['TOOLS'] + ('sbctl',)},
            'boot/limine-splash.png': 'png',
            f'boot/{MACHINE_ID}/{KERNEL}/vmlinuz-{KERNEL}': 'MZ kernel',
            f'boot/{MACHINE_ID}/{KERNEL}/initramfs-{KERNEL}': 'initramfs',
        }
        if windows:
            files['boot/EFI/Microsoft/Boot/bootmgfw.efi'] = 'MZ windows'
        if fwupd:
            files['usr/lib/fwupd/efi/fwupdx64.efi'] = 'MZ fwupd'
            files['etc/fwupd/fwupd.conf'] = '[fwupd]\n# use `man 5 fwupd.conf` for documentation\n'
        for name, text in files.items():
            self.host(name).parent.mkdir(parents=True, exist_ok=True)
            self.host(name).write_text(text)
        for hook in self.host('etc/boot/hooks').rglob('*'):
            hook.chmod(0o755)
        self.host('boot/EFI/limine').mkdir(parents=True)
        self.host('boot/EFI/limine/limine_x64.efi').write_bytes(LOADER)
        self.host('var/lib/pacman').mkdir(parents=True)
        self.set_flags(secure_boot=False, setup=True)
        self.regenerate()

    def host(self, path):
        return self.root / path.lstrip('/')

    def set_flags(self, secure_boot, setup):
        efivars = self.host('sys/firmware/efi/efivars')
        efivars.mkdir(parents=True, exist_ok=True)
        (efivars / f'SecureBoot-{EFI_GLOBAL}').write_bytes(bytes([6, 0, 0, 0, int(secure_boot)]))
        (efivars / f'SetupMode-{EFI_GLOBAL}').write_bytes(bytes([6, 0, 0, 0, int(setup)]))
        (efivars / f'SecureBoot-{GUID}').write_bytes(bytes([6, 0, 0, 0, 1]))  # a vendor's own, never read
        for name in ('PK', 'KEK'):
            (efivars / f'{name}-{EFI_GLOBAL}').write_bytes(repr(self.firmware[name]).encode())
        (efivars / f'db-{GUID}').write_bytes(repr(self.firmware['DB']).encode())

    def vendor_keys(self):
        """The firmware's own keys, as it ships them, out of Setup Mode."""
        self.firmware = {db: [(name.encode(), name) for name in names] for db, names in VENDOR.items()}
        self.set_flags(secure_boot=False, setup=False)

    def settings(self):
        values = {}
        for name in ('etc/limine-entry-tool.conf', *sorted(self.host('etc/limine-entry-tool.d').glob('*.conf'))):
            path = self.host(str(name))
            if path.exists():
                values.update(re.findall(r'(?m)^\s*(\w+)=(\S*)', path.read_text()))
        values.pop('ENABLE_ENROLL_LIMINE_CONFIG', None)
        values.update(re.findall(r'(?m)^\s*(\w+)=(\S*)', self.host('etc/default/limine').read_text()))
        return values

    def regenerate(self):
        """limine-mkinitcpio: the entries anew, with hashes under ENABLE_VERIFICATION, then the post hooks:
        enrol limine.conf in a clean loader when ENABLE_ENROLL_LIMINE_CONFIG says so, and sign it once
        sbctl has keys. Top-level options, such as the wallpaper, stay as they are."""
        settings, conf = self.settings(), self.host('boot/limine.conf')
        top = conf.read_text().split('\n/', 1)[0].splitlines() if conf.exists() else ['timeout: 5']
        if not any(line.startswith('wallpaper:') for line in top):
            top.append('wallpaper: boot():/limine-splash.png')
        verify = settings.get('ENABLE_VERIFICATION') == 'yes'

        def file(name):
            data = self.host(f'boot/{MACHINE_ID}/{KERNEL}/{name}').read_bytes()
            return f'boot():/{MACHINE_ID}/{KERNEL}/{name}' + (f'#{b2(data)}' if verify else '')

        lines = [*top, '', '/+CachyOS', f'comment: machine-id={MACHINE_ID}', f'  //{KERNEL}', '  protocol: linux']
        lines += [f'  path: {file(f"vmlinuz-{KERNEL}")}', f'  module_path: {file(f"initramfs-{KERNEL}")}']
        lines += ['  cmdline: quiet splash rw rootflags=subvol=/@', '']
        if self.windows:
            lines += ['/Windows', 'protocol: efi', 'path: boot():/EFI/Microsoft/Boot/bootmgfw.efi', '']
        conf.write_text('\n'.join(lines))
        self.enrol_config()

    def enrol_config(self):
        """The reset and enrolment hooks, and limine-enroll-config: a clean loader, limine.conf's checksum in
        it when ENABLE_ENROLL_LIMINE_CONFIG says so, and the signature once sbctl has keys."""
        loader = LOADER
        if self.settings().get('ENABLE_ENROLL_LIMINE_CONFIG') == 'yes' and not self.fail_enrol:
            loader = loader.replace(b'0' * 128, b2(self.host('boot/limine.conf').read_bytes()).encode())
        if self.own and not self.fail_enrol:
            loader += SIGNATURE + self.own['DB']
        self.host('boot/EFI/limine/limine_x64.efi').write_bytes(loader)

    def reset_enrolment(self):
        """limine-reset-enroll: the clean loader, without a checksum or a signature."""
        self.host('boot/EFI/limine/limine_x64.efi').write_bytes(LOADER)

    KEYS = (('PK', 'PK'), ('KEK', 'KEK'), ('DB', 'db'))

    @property
    def own(self):
        """This machine's certificates, or None while sbctl has no whole set it can sign with."""
        found = {}
        for db, name in self.KEYS:
            key, pem = (self.host(f'var/lib/sbctl/keys/{name}/{name}.{kind}') for kind in ('key', 'pem'))
            if not all(path.is_file() and path.stat().st_size for path in (key, pem)):
                return None
            found[db] = ssl.PEM_cert_to_DER_cert(pem.read_text())
        return found

    def create_keys(self):
        """As sbctl 0.18 does: three folders count as a whole set, and with fewer it makes every key anew.
        It writes the owner's UUID first, but only where there is no file for it."""
        owner = self.host('var/lib/sbctl/GUID')
        if not owner.exists():
            owner.parent.mkdir(parents=True, exist_ok=True)
            owner.write_text(GUID)
        self.hook_before_keys = self.host(SCRIPT['KERNEL_HOOK']).is_file()
        folders = [self.host(f'var/lib/sbctl/keys/{name}') for _, name in self.KEYS]
        if all(folder.is_dir() for folder in folders):
            return
        self.key_sets = getattr(self, 'key_sets', 0) + 1
        for (db, name), folder in zip(self.KEYS, folders, strict=True):
            folder.mkdir(parents=True, exist_ok=True)
            certificate = ssl.DER_cert_to_PEM_cert(f'this machine {db}, set {self.key_sets}'.encode())
            for kind, text in (('key', 'private'), ('pem', certificate)):
                descriptor = os.open(folder / f'{name}.{kind}', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o400)
                with open(descriptor, 'w') as handle:
                    handle.write(text)

    def enrol(self, arguments):
        if not self.flag('SetupMode'):
            raise RuntimeError('sbctl enroll-keys failed: the firmware is not in Setup Mode')
        if self.host('var/lib/sbctl/GUID').read_text() != GUID:
            raise RuntimeError('sbctl enroll-keys failed: invalid UUID')
        if self.option_rom and '--microsoft' not in arguments:
            raise RuntimeError('sbctl enroll-keys failed: found an option ROM in the TPM event log')
        extra = MICROSOFT if '--microsoft' in arguments else {}
        self.firmware = {
            db: [(self.own[db], f'own {db}')] + [(n.encode(), n) for n in extra.get(db, [])] for db in self.own
        }
        self.set_flags(secure_boot=False, setup=False)

    def flag(self, name):
        return next(self.host('sys/firmware/efi/efivars').glob(f'{name}-*')).read_bytes()[4] == 1

    def signed(self, path):
        return self.own is not None and self.host(path).read_bytes().endswith(SIGNATURE + self.own['DB'])

    def __call__(self, *command):
        self.calls.append(command)
        assert not set(command) & set(FORBIDDEN), command
        match command:
            case ('findmnt', '--json', '--mountpoint', target, *_):
                if target not in self.mounts:
                    raise RuntimeError(f'findmnt: {target} is not mounted')
                return json.dumps({'filesystems': [{'source': '/dev/x', **self.mounts[target]}]})
            case ('limine', '--version'):
                return f'{self.version}\nCopyright (C) 2019-2026 Mintsuki and contributors.\n'
            case ('sbctl', 'status', '--json'):
                return json.dumps(
                    {'installed': self.host('var/lib/sbctl/keys').is_dir(), 'setup_mode': self.flag('SetupMode')}
                )
            case ('sbctl', 'create-keys'):
                self.create_keys()
                return 'Created Owner UUID\nCreating secure boot keys...✓\n'
            case ('sbctl', 'list-enrolled-keys', '--json'):
                return json.dumps(
                    {
                        db: [{'Raw': base64.b64encode(der).decode(), 'Subject': {'CommonName': n}} for der, n in keys]
                        for db, keys in self.firmware.items()
                    }
                )
            case ('sbctl', 'enroll-keys', *arguments):
                self.enrol(arguments)
                return 'Enrolling keys to EFI variables...✓\n'
            case ('sbctl', 'verify', '--json', path):
                return json.dumps([{'file_name': path, 'is_signed': 1 if self.signed(path) else 0}])
            case ('sbctl', 'list-files', '--json'):
                there = [entry for entry in self.database if self.host(entry['output_file']).is_file()]
                return json.dumps([{**entry, 'is_signed': self.signed(entry['output_file'])} for entry in there])
            case ('sbctl', 'sign', '-s', '-o', output, source):
                self.host(output).write_bytes(self.host(source).read_bytes() + SIGNATURE + self.own['DB'])
                self.database.append({'file': source, 'output_file': output})
            case ('limine-mkinitcpio',):
                self.regenerate()
            case ('limine-reset-enroll',):
                self.reset_enrolment()
            case ('limine-enroll-config',):
                self.enrol_config()
            case _:
                raise AssertionError(f'unexpected command {command}')
        return ''

    def writes(self):
        return [c for c in self.calls if c[0] in WRITES or (len(c) > 1 and c[1] in WRITES)]

    def files(self):
        """Every file under the root with its content and mode, but the lock the tools share."""
        return {
            str(p.relative_to(self.root)): (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
            for p in sorted(self.root.rglob('*'))
            if p.is_file() and not p.is_symlink() and 'run/lock' not in str(p)
        }


class SecureBootCase(unittest.TestCase):
    def setUp(self, **machine):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.state = Path(directory.name, 'root'), Path(directory.name, 'state')
        self.root.mkdir()
        self.machine = FakeMachine(self.root, **machine)

    def tool(self):
        return SecureBoot(self.root, self.machine, self.state)

    def quietly(self, step, *arguments):
        """Run a step of a new tool, returning its result, notes and what it printed to stderr."""
        tool, err = self.tool(), io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            result = getattr(tool, step)(*arguments)
        return result, tool.notes, err.getvalue()

    def check(self):
        lines, problems = self.tool().check()
        return '\n'.join(lines), problems

    def set_up(self, microsoft=True):
        """Prepare, enrol and start with Secure Boot on, as a person would."""
        self.quietly('prepare')
        self.quietly('enroll', microsoft)
        self.machine.set_flags(secure_boot=True, setup=False)

    def read(self, name):
        return self.machine.host(name).read_text()

    def state_files(self):
        return {str(p): p.read_bytes() for p in sorted(self.state.rglob('*')) if p.is_file()}

    def assertRefusedUnchanged(self, step, *arguments, message=''):
        before, state = self.machine.files(), self.state_files()
        self.machine.calls.clear()
        with self.assertRaisesRegex(RuntimeError, message):
            self.quietly(step, *arguments)
        self.assertEqual(self.machine.writes(), [])
        self.assertEqual(self.machine.files(), before)
        self.assertEqual(self.state_files(), state)


class GuardTests(SecureBootCase):
    KERNEL_PATH = f'/boot/{MACHINE_ID}/{KERNEL}/vmlinuz-{KERNEL}'
    # What breaks the baseline or the step, and the refusal that names it.
    BREAKERS = {
        'did not start through UEFI': lambda m: shutil.rmtree(m.host('sys/firmware/efi')),
        'limine-entry-tool is missing': lambda m: m.host('usr/bin/limine-entry-tool').unlink(),
        'older than 12': lambda m: setattr(m, 'version', 'Limine 11.4.1'),
        'post.d/ runs limine-enroll-config': lambda m: m.host('etc/boot/hooks/post.d/90-limine-enroll-config').unlink(),
        'pre.d/ runs limine-reset-enroll': lambda m: m.host('etc/boot/hooks/pre.d/10-limine-reset-enroll').rename(
            m.host('etc/boot/hooks/pre.d/10-limine-reset-enroll.disabled')
        ),
        r'not mounted at /boot \(ESP_PATH /efi\)': lambda m: (
            m.host('etc/default/limine').write_text(DEFAULTS.replace('/boot', '/efi')),
            m.mounts.update({'/efi': {'fstype': 'vfat', 'fsroot': '/'}}),
        ),
        r'not mounted at /boot \(ESP_PATH /boot\)': lambda m: m.mounts.update(
            {'/boot': {'fstype': 'btrfs', 'fsroot': '/@boot'}}
        ),
        'ENABLE_UKI=yes': lambda m: m.host('etc/limine-entry-tool.conf').write_text('ENABLE_UKI=yes\n'),
        'HOOKS lack systemd': lambda m: m.host('etc/mkinitcpio.conf').write_text(
            'HOOKS=(base udev autodetect modconf block encrypt filesystems fsck)\n'
        ),
        'runs from a snapshot': lambda m: m.mounts.update(
            {'/': {'fstype': 'btrfs', 'fsroot': '/@/.snapshots/4/snapshot'}}
        ),
        'runs from a snapshot: start': lambda m: m.mounts.update({'/': {'fstype': 'overlay', 'fsroot': '/'}}),
        'post.d/ runs limine-enroll-config, so': lambda m: m.host(
            'etc/boot/hooks/post.d/90-limine-enroll-config'
        ).chmod(0o644),
        'pre.d/ runs limine-reset-enroll, so': lambda m: shutil.rmtree(m.host('etc/boot/hooks/pre.d')),
        'Limine is older': lambda m: setattr(m, 'version', 'no version'),
        'package transaction is running': lambda m: m.host('var/lib/pacman/db.lck').write_text(''),
        'sbctl is not installed': lambda m: m.host('usr/bin/sbctl').unlink(),
        'sbctl.conf keeps the keys in /elsewhere': lambda m: (
            m.host('etc/sbctl').mkdir(),
            m.host('etc/sbctl/sbctl.conf').write_text('keydir: /elsewhere\n'),
        ),
        "sbctl.conf keeps the owner's UUID in /elsewhere": lambda m: (
            m.host('etc/sbctl').mkdir(),
            m.host('etc/sbctl/sbctl.conf').write_text('keydir: /var/lib/sbctl/keys\nguid: /elsewhere\n'),
        ),
        'Limine reads it instead': lambda m: m.host('boot/EFI/limine/limine.conf').write_text('timeout: 1\n'),
        'not in Setup Mode': lambda m: m.vendor_keys(),
        'sets ENABLE_ENROLL_LIMINE_CONFIG=no outside': lambda m: m.host('etc/default/limine').write_text(
            DEFAULTS + 'ENABLE_ENROLL_LIMINE_CONFIG=no\n'
        ),
        'malformed': lambda m: m.host('etc/default/limine').write_text(DEFAULTS + SCRIPT['BEGIN']),
        'does more than exit': lambda m: (
            m.host('etc/initcpio/post').mkdir(parents=True),
            m.host(SCRIPT['KERNEL_HOOK']).write_text('#!/bin/sh\nsbctl sign "$1"\n'),
        ),
        'does more than exit, so': lambda m: (
            m.host('etc/initcpio/post').mkdir(parents=True),
            m.host(SCRIPT['KERNEL_HOOK']).symlink_to('/usr/bin/true'),
        ),
        'sbctl signs .*vmlinuz': lambda m: m.database.append(
            {'file': GuardTests.KERNEL_PATH, 'output_file': GuardTests.KERNEL_PATH}
        ),
    }

    def test_every_refusal_of_prepare_comes_before_any_write(self):
        for refusal, breaker in self.BREAKERS.items():
            with self.subTest(refusal=refusal):
                self.setUp()
                breaker(self.machine)
                self.assertRefusedUnchanged('prepare', message=refusal)

    def test_enrolment_refuses_what_changed_since_prepare_before_any_write(self):
        breakers = {
            'package transaction is running': self.BREAKERS['package transaction is running'],
            'post/sbctl is missing': lambda m: m.host(SCRIPT['KERNEL_HOOK']).unlink(),
            'no keys to enrol yet': lambda m: m.host('var/lib/sbctl/keys/db/db.pem').unlink(),
        }
        for refusal, breaker in breakers.items():
            with self.subTest(refusal=refusal):
                self.setUp()
                self.quietly('prepare')
                breaker(self.machine)
                self.assertRefusedUnchanged('enroll', True, message=refusal)

    def test_the_layouts_that_are_the_baseline_too(self):
        for name, change in {
            'the partition found by its mount': lambda m: m.host('etc/default/limine').write_text(
                DEFAULTS.replace('ESP_PATH="/boot"\n', '')
            ),
            'a hook under another name': lambda m: (
                m.host('etc/boot/hooks/post.d/90-limine-enroll-config').unlink(),
                m.host('usr/bin/limine-enroll-config').chmod(0o755),
                m.host('etc/boot/hooks/post.d/90-enrol').symlink_to(m.host('usr/bin/limine-enroll-config')),
            ),
            'a module that adds a hook': lambda m: (
                m.host('etc/mkinitcpio.conf.d').mkdir(),
                m.host('etc/mkinitcpio.conf.d/x.conf').write_text('HOOKS+=(btrfs)\n'),
            ),
        }.items():
            with self.subTest(name):
                self.setUp()
                change(self.machine)
                self.assertEqual(self.tool().baseline(), [])

    def test_sbctls_configuration_with_its_usual_key_folder_is_accepted(self):
        self.machine.host('etc/sbctl').mkdir()
        self.machine.host('etc/sbctl/sbctl.conf').write_text('keydir: /var/lib/sbctl/keys\n')
        self.assertTrue(self.quietly('prepare')[0])

    def test_a_shim_setting_kept_on_purpose_is_refused_before_any_write(self):
        self.setUp(fwupd=True)
        self.machine.host('etc/fwupd/fwupd.conf').write_text('[uefi_capsule]\nDisableShimForSecureBoot=false\n')
        self.assertRefusedUnchanged('prepare', message='DisableShimForSecureBoot=false')

    def test_enrolment_needs_the_keys_and_a_prepared_boot_chain(self):
        self.assertRefusedUnchanged('enroll', True, message='run --prepare first')
        self.quietly('prepare')
        self.machine.host('boot/EFI/limine/limine_x64.efi').write_bytes(LOADER)  # unsigned, as before
        self.assertRefusedUnchanged('enroll', True, message='run --prepare first')

    def test_enrolment_needs_setup_mode_and_deletes_no_keys_to_get_there(self):
        self.quietly('prepare')
        self.machine.vendor_keys()
        self.machine.calls.clear()
        with self.assertRaisesRegex(RuntimeError, 'not in Setup Mode'):
            self.quietly('enroll', True)
        self.assertEqual(self.machine.writes(), [])
        self.assertEqual([der for der, _ in self.machine.firmware['PK']], [b'Vendor Platform Key'])

    def test_main_runs_as_root_only_and_takes_microsoft_with_enroll_only(self):
        main = SCRIPT['main']
        with (
            mock.patch('os.geteuid', return_value=1000),
            contextlib.redirect_stderr(io.StringIO()) as err,
            self.assertRaises(SystemExit),
        ):
            main(['--check'])
        self.assertIn('run it as root', err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            main(['--prepare', '--no-microsoft'])
        self.assertIn('go with --enroll', err.getvalue())


class PrepareTests(SecureBootCase):
    def test_prepare_signs_the_boot_chain_with_new_keys(self):
        changed, notes, _ = self.quietly('prepare')
        self.assertTrue(changed)
        self.assertTrue(self.machine.hook_before_keys, 'the kernel hook comes before the keys')
        hook = self.machine.host(SCRIPT['KERNEL_HOOK'])
        self.assertEqual((hook.read_text(), stat.S_IMODE(hook.stat().st_mode)), (SCRIPT['KERNEL_HOOK_TEXT'], 0o755))
        self.assertEqual(
            self.read('etc/default/limine'),
            DEFAULTS
            + '\n'
            + SCRIPT['BEGIN']
            + 'ENABLE_ENROLL_LIMINE_CONFIG=yes\nENABLE_VERIFICATION=yes\nENABLE_UKI=no\n'
            + SCRIPT['END'],
        )
        splash = b2(self.machine.host('boot/limine-splash.png').read_bytes())
        self.assertIn(f'wallpaper: boot():/limine-splash.png#{splash}\n', self.read('boot/limine.conf'))
        loader = self.machine.host('boot/EFI/limine/limine_x64.efi').read_bytes()
        self.assertIn(b2(self.machine.host('boot/limine.conf').read_bytes()).encode(), loader)
        self.assertTrue(self.machine.signed('/boot/EFI/limine/limine_x64.efi'))
        self.assertNotIn(('sbctl', 'enroll-keys', '--microsoft'), self.machine.calls)
        self.assertEqual(self.machine.firmware['PK'], [], 'preparing enrols nothing')
        self.assertIn('next: --enroll, with the firmware still in Setup Mode', notes)
        self.assertEqual(self.check()[1], [])

    def test_prepare_copies_each_file_first_and_records_the_result(self):
        before = self.machine.files()
        self.quietly('prepare')
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        (copies,) = self.state.glob('before-*')
        self.assertEqual(stat.S_IMODE(copies.stat().st_mode), 0o700)
        for name in ('etc/default/limine', 'boot/limine.conf', 'boot/EFI/limine/limine_x64.efi'):
            self.assertEqual((copies / name).read_bytes(), before[name][0], name)
        record = json.loads((self.state / 'secure-boot.json').read_text())
        self.assertIn('created the keys in /var/lib/sbctl/keys', record['prepared']['changes'])

    def test_a_repeated_prepare_changes_nothing(self):
        self.quietly('prepare')
        before, record = self.machine.files(), (self.state / 'secure-boot.json').read_text()
        self.machine.calls.clear()
        changed, _, _ = self.quietly('prepare')
        self.assertFalse(changed)
        self.assertEqual(self.machine.writes(), [])
        self.assertEqual(self.machine.files(), before)
        self.assertEqual(len(list(self.state.glob('before-*'))), 1)
        self.assertEqual((self.state / 'secure-boot.json').read_text(), record)

    def test_a_failed_enrolment_hook_stops_prepare_and_the_next_one_finishes(self):
        self.machine.fail_enrol = True
        with self.assertRaisesRegex(RuntimeError, 'after limine-mkinitcpio: .*not signed'):
            self.quietly('prepare')
        self.machine.fail_enrol = False
        changed, _, _ = self.quietly('prepare')
        self.assertTrue(changed)
        self.assertEqual(self.check()[1], [])

    def test_a_changed_wallpaper_is_enrolled_at_once_after_the_edit(self):
        self.set_up()
        self.machine.host('boot/limine-splash.png').write_text('another png')
        self.machine.calls.clear()
        self.assertTrue(self.quietly('prepare')[0])
        writes = [c[0] for c in self.machine.writes()]
        self.assertEqual(writes, ['limine-reset-enroll', 'limine-enroll-config'])
        self.assertEqual(self.check()[1], [])

    def test_a_failed_rebuild_after_enrolment_warns_against_starting_with_secure_boot(self):
        self.set_up()
        self.machine.host(SCRIPT['KERNEL_HOOK']).unlink()
        self.machine.fail_enrol = True
        with self.assertRaisesRegex(RuntimeError, 'if you must, turn Secure Boot off'):
            self.quietly('prepare')

    def test_a_failed_enrolment_of_limine_conf_never_leaves_a_loader_that_refuses_it(self):
        self.set_up()
        self.machine.host('boot/limine-splash.png').write_text('another png')
        machine, moments = type(self.machine).__call__, []

        def failing(*arguments):
            machine(self.machine, *arguments)
            if arguments == ('limine-enroll-config',):
                raise RuntimeError('killed after it wrote the loader')
            return ''

        write = SCRIPT['write']

        def watched(path, *arguments):
            write(path, *arguments)
            held = re.findall(rb'[0-9a-f]{128}', self.machine.host('boot/EFI/limine/limine_x64.efi').read_bytes())
            now = b2(self.machine.host('boot/limine.conf').read_bytes()).encode()
            moments.append(held in ([], [b'0' * 128], [now]))

        tool = SecureBoot(self.root, failing, self.state)
        config = self.read('boot/limine.conf')
        with (
            mock.patch.dict(SecureBoot.replace_config.__globals__, write=watched),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, 'as they were before this run: killed'),
        ):
            tool.replace_config(config + '# a new line\n')
        self.assertEqual(set(moments), {True})
        self.assertEqual(self.read('boot/limine.conf'), config)
        self.assertEqual(self.check()[1], [])

    def test_a_failed_enrolment_puts_back_a_limine_conf_with_other_line_endings_byte_for_byte(self):
        self.set_up()
        config, loader = self.machine.host('boot/limine.conf'), self.machine.host('boot/EFI/limine/limine_x64.efi')
        config.write_bytes(config.read_bytes().replace(b'\n', b'\r\n'))
        self.machine('limine-reset-enroll')
        self.machine('limine-enroll-config')
        self.machine.host('boot/limine-splash.png').write_text('another png')
        before = config.read_bytes(), loader.read_bytes()
        self.assertIn(b2(before[0]).encode(), before[1])
        machine = type(self.machine).__call__

        def failing(*arguments):
            if arguments == ('limine-enroll-config',):
                raise RuntimeError('no space')
            return machine(self.machine, *arguments)

        tool = SecureBoot(self.root, failing, self.state)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, 'as they were before this run: no space'),
        ):
            tool.prepare()
        self.assertEqual((config.read_bytes(), loader.read_bytes()), before)

    def test_a_failed_command_stops_prepare_even_where_the_boot_files_look_right(self):
        for command, message in {
            'limine-mkinitcpio': 'after limine-mkinitcpio: no space.*do not enrol the keys',
            'limine-enroll-config': 'as they were before this run: no space',
            'limine-reset-enroll': 'as they were before this run: limine-reset-enroll left a checksum',
        }.items():
            with self.subTest(command):
                self.setUp()
                machine = type(self.machine).__call__
                if command == 'limine-reset-enroll':
                    self.set_up()
                    self.machine.host('boot/limine-splash.png').write_text('another png')
                boot = {name: held for name, held in self.machine.files().items() if name.startswith('boot/')}

                def failing(*arguments, command=command, machine=machine):
                    if arguments != (command,):
                        return machine(self.machine, *arguments)
                    if command == 'limine-reset-enroll':
                        return ''  # it reports success where it failed to unpack the loader
                    if command == 'limine-mkinitcpio':
                        machine(self.machine, *arguments)
                    raise RuntimeError('no space')

                tool = SecureBoot(self.root, failing, self.state)
                with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, message):
                    tool.prepare()
                if command != 'limine-mkinitcpio':
                    left = {name: held for name, held in self.machine.files().items() if name.startswith('boot/')}
                    self.assertEqual(left, boot)
                self.assertIn('preparing', json.loads((self.state / 'secure-boot.json').read_text()))

    def test_a_loader_without_a_place_for_the_checksum_is_damaged(self):
        self.machine.host('boot/EFI/limine/limine_x64.efi').write_bytes(b'MZ limine')
        with self.assertRaisesRegex(RuntimeError, 'it is damaged, or not Limine 12'):
            self.tool().enrolled_checksum()

    def test_limine_conf_changes_only_under_the_lock_of_cachyos_tools(self):
        locked = []

        def watching(*command):
            if command[0] in ('limine-reset-enroll', 'limine-enroll-config'):
                with open(self.machine.host(SCRIPT['LOCK'])) as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        locked.append(command[0])
            return self.machine(*command)

        with contextlib.redirect_stdout(io.StringIO()):
            SecureBoot(self.root, watching, self.state).prepare()
        self.assertEqual(locked, ['limine-reset-enroll', 'limine-enroll-config'])

    def test_private_keys_that_others_can_reach_are_refused_and_reported(self):
        for problem, spoil in {
            'readable by the group': lambda key: key.chmod(0o440),
            'readable by everyone': lambda key: key.chmod(0o404),
            'a link': lambda key: (key.rename(key.with_name('elsewhere')), key.symlink_to('elsewhere')),
        }.items():
            with self.subTest(problem):
                self.setUp()
                self.set_up()
                key = self.machine.host('var/lib/sbctl/keys/KEK/KEK.key')
                spoil(key)
                name = '/var/lib/sbctl/keys/KEK/KEK.key'
                self.assertEqual(self.check()[1], [f'{name} can be read by other users than root'])
                with self.assertRaisesRegex(RuntimeError, f'another user can read: {name}; make them root-only'):
                    self.quietly('prepare')
        self.setUp()
        self.set_up()
        self.assertEqual(self.tool().unsafe_keys(), [])
        with mock.patch('os.geteuid', return_value=os.geteuid() + 1):
            self.assertEqual(len(self.tool().unsafe_keys()), 3)

    def test_keys_that_sbctl_did_not_finish_are_not_used(self):
        self.machine.create_keys = lambda: self.machine.host('var/lib/sbctl/keys/PK').mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, 'create-keys left no whole set of keys'):
            self.quietly('prepare')

    def test_a_file_keeps_its_mode_and_the_copies_and_the_record_are_private(self):
        self.machine.host('etc/default/limine').chmod(0o600)
        self.quietly('prepare')
        self.assertEqual(stat.S_IMODE(self.machine.host('etc/default/limine').stat().st_mode), 0o600)
        self.assertEqual({stat.S_IMODE(p.stat().st_mode) for p in self.state.rglob('*') if p.is_file()}, {0o600})

    def test_a_missing_wallpaper_does_not_stop_prepare(self):
        self.machine.host('boot/limine-splash.png').unlink()
        self.quietly('prepare')
        self.assertIn('wallpaper: boot():/limine-splash.png\n', self.read('boot/limine.conf'))

    def test_an_incomplete_set_of_keys_moves_aside_for_a_whole_one(self):
        """sbctl calls three folders a whole set, and with one missing writes over the others."""
        for problem, spoil in {
            'an empty certificate': lambda keys: (keys / 'db/db.pem').write_text(''),
            'an empty private key': lambda keys: (keys / 'PK/PK.key').write_text(''),
            'a missing folder': lambda keys: shutil.rmtree(keys / 'KEK'),
        }.items():
            with self.subTest(problem):
                self.setUp()
                self.machine.create_keys()
                keys = self.machine.host('var/lib/sbctl/keys')
                for path in keys.glob('*/*'):
                    path.chmod(0o600)
                spoil(keys)
                left = {str(p.relative_to(keys)): p.read_bytes() for p in keys.glob('*/*')}
                self.assertIn('not a whole set', self.check()[0])
                self.quietly('prepare')
                (aside,) = keys.parent.glob('keys-incomplete-*')
                self.assertEqual({str(p.relative_to(aside)): p.read_bytes() for p in aside.glob('*/*')}, left)
                self.assertEqual(self.check()[1], [])
                self.quietly('enroll', True)
                self.assertEqual(self.machine.firmware['PK'][0][0], self.machine.own['PK'])

    def test_a_lost_owners_uuid_is_written_again_beside_the_same_keys(self):
        for lose in (lambda path: path.write_text(''), lambda path: path.unlink()):
            with self.subTest():
                self.setUp()
                self.quietly('prepare')
                own = self.machine.own
                lose(self.machine.host('var/lib/sbctl/GUID'))
                self.assertIn("owner's UUID", self.check()[1][0])
                with self.assertRaisesRegex(RuntimeError, 'run --prepare first'):
                    self.quietly('enroll', True)
                self.assertTrue(self.quietly('prepare')[0])
                self.assertEqual(self.check()[1], [])
                self.assertTrue(self.quietly('enroll', True)[0])
                self.assertEqual(self.machine.own, own)

    def test_a_missing_fallback_loader_is_a_note(self):
        self.set_up()
        self.machine.host('boot/EFI/BOOT/BOOTX64.EFI').unlink(missing_ok=True)
        tool = self.tool()
        tool.check()
        self.assertTrue(any('limine-install --fallback' in note for note in tool.notes), tool.notes)

    def test_a_missing_loader_is_refused_with_the_command_that_brings_it_back(self):
        self.machine.host('boot/EFI/limine/limine_x64.efi').unlink()
        with self.assertRaisesRegex(RuntimeError, 'sudo limine-reset-enroll unpacks it'):
            self.quietly('prepare')

    def test_the_private_keys_are_never_read(self):
        real = open

        def guarded(file, mode='r', *arguments, **options):
            if str(file).endswith('.key') and mode.startswith('r'):
                raise AssertionError(f'read {file}')
            return real(file, mode, *arguments, **options)

        with mock.patch('builtins.open', guarded), mock.patch('io.open', guarded):
            self.set_up()
            self.check()

    def test_after_enrolment_prepare_restores_its_files_without_setup_mode(self):
        self.set_up()
        self.machine.host(SCRIPT['KERNEL_HOOK']).unlink()
        self.machine.calls.clear()
        changed, _, _ = self.quietly('prepare')
        self.assertTrue(changed)
        self.assertTrue(self.machine.host(SCRIPT['KERNEL_HOOK']).is_file())
        self.assertNotIn(('sbctl', 'create-keys'), self.machine.calls)
        self.assertFalse(any(c[:2] == ('sbctl', 'enroll-keys') for c in self.machine.calls))

    def test_an_earlier_setup_that_does_the_same_is_accepted_as_it_is(self):
        """Secure Boot set up by hand or by a supplement's tool: its own lines and an override that only exits."""
        self.set_up()
        theirs = '# BEGIN another tool\nENABLE_ENROLL_LIMINE_CONFIG=yes\nENABLE_VERIFICATION=yes\nENABLE_UKI=no\n'
        self.machine.host('etc/default/limine').write_text(DEFAULTS + theirs + '# END another tool\n')
        self.machine.host(SCRIPT['KERNEL_HOOK']).write_text('#!/bin/bash\n# Another tool.\nexit 0\n')
        before = self.machine.files()
        self.machine.calls.clear()
        changed, _, _ = self.quietly('prepare')
        self.assertFalse(changed)
        self.assertEqual((self.machine.writes(), self.machine.files()), ([], before))
        report, problems = self.check()
        self.assertEqual(problems, [])
        self.assertIn(
            'Limine settings: ENABLE_ENROLL_LIMINE_CONFIG=yes ENABLE_VERIFICATION=yes ENABLE_UKI=no\n', report
        )
        self.assertIn('not written by Shaffy OS', report)

    def test_power_hibernation_still_regenerates_with_this_configuration(self):
        self.set_up()
        hibernation = HIBERNATION['Hibernation'](self.root, self.machine, self.state, False, lambda path: 0)
        self.assertEqual(HIBERNATION['limine_settings'](hibernation.path)['ENABLE_ENROLL_LIMINE_CONFIG'], 'yes')
        self.assertEqual(hibernation.limine(), '/boot/limine.conf')
        # A regeneration, such as power.hibernation or the boot splash runs, enrols and signs again.
        self.machine.host(f'boot/{MACHINE_ID}/{KERNEL}/initramfs-{KERNEL}').write_text('initramfs with a resume')
        self.machine('limine-mkinitcpio')
        self.assertEqual(self.check()[1], [])


class EnrolTests(SecureBootCase):
    def enrolments(self):
        return [c for c in self.machine.calls if c[:2] == ('sbctl', 'enroll-keys')]

    def test_enrolment_keeps_microsofts_keys_by_default(self):
        self.quietly('prepare')
        changed, notes, err = self.quietly('enroll', True)
        self.assertTrue(changed)
        self.assertEqual(self.enrolments(), [('sbctl', 'enroll-keys', '--microsoft')])
        self.assertEqual(err, '')
        self.assertEqual([der for der, _ in self.machine.firmware['PK']], [self.machine.own['PK']])
        self.assertIn('Microsoft UEFI CA 2023', [n for _, n in self.machine.firmware['DB']])
        record = json.loads((self.state / 'secure-boot.json').read_text())
        self.assertTrue(record['enrolled']['microsoft'])
        self.assertNotIn('enrolling', record)
        self.assertTrue(any('turn Secure Boot on' in note for note in notes))
        (copies,) = (c for c in self.state.glob('before-*') if (c / 'sys').exists())
        for name in (f'SetupMode-{EFI_GLOBAL}', f'PK-{EFI_GLOBAL}', f'KEK-{EFI_GLOBAL}', f'db-{GUID}'):
            self.assertTrue((copies / 'sys/firmware/efi/efivars' / name).is_file(), name)

    def test_without_microsofts_keys_it_warns_and_enrols_only_this_machines(self):
        self.quietly('prepare')
        changed, _, err = self.quietly('enroll', False)
        self.assertTrue(changed)
        self.assertEqual(self.enrolments(), [('sbctl', 'enroll-keys')])
        self.assertIn("warning: Enrolling without Microsoft's keys", err)
        self.assertIn('option ROMs', err)
        self.assertEqual({n for db in self.machine.firmware.values() for _, n in db}, {'own PK', 'own KEK', 'own DB'})

    def test_without_microsofts_keys_windows_is_refused(self):
        self.setUp(windows=True)
        self.quietly('prepare')
        self.machine.calls.clear()
        with self.assertRaisesRegex(RuntimeError, "Windows's boot manager"):
            self.quietly('enroll', False)
        self.assertEqual(self.enrolments(), [])

    def test_sbctls_safeguard_is_never_forced(self):
        self.quietly('prepare')
        self.machine.option_rom = True
        with self.assertRaisesRegex(RuntimeError, 'option ROM'):
            self.quietly('enroll', False)
        self.assertEqual(self.enrolments(), [('sbctl', 'enroll-keys')])
        self.assertNotIn('enrolling', json.loads((self.state / 'secure-boot.json').read_text()))

    def test_an_enrolment_the_firmware_does_not_hold_is_an_error_and_stays_on_record(self):
        def nothing(machine):
            pass

        def without_microsoft(machine):
            machine.firmware = {db: [(machine.own[db], f'own {db}')] for db in machine.own}

        def without_ours(machine):
            machine.firmware = {db: [(n.encode(), n) for n in MICROSOFT.get(db, [])] for db in machine.own}

        for name, done in {
            'nothing was written': nothing,
            "Microsoft's are missing": without_microsoft,
            "this machine's are missing": without_ours,
        }.items():
            with self.subTest(name):
                self.setUp()
                self.quietly('prepare')
                self.machine.enrol = lambda arguments, done=done: done(self.machine)
                with self.assertRaisesRegex(RuntimeError, 'does not list this machine'):
                    self.quietly('enroll', True)
                self.assertIn('enrolling', json.loads((self.state / 'secure-boot.json').read_text()))

    def test_an_enrolment_that_failed_half_way_stays_on_record(self):
        self.quietly('prepare')

        def half(arguments):
            self.machine.firmware['DB'] = [(self.machine.own['DB'], 'own DB')]
            raise RuntimeError('sbctl enroll-keys failed: the firmware refused KEK')

        self.machine.enrol = half
        with self.assertRaisesRegex(RuntimeError, 'refused KEK'):
            self.quietly('enroll', True)
        self.assertIn('enrolling', json.loads((self.state / 'secure-boot.json').read_text()))

    def test_an_enrolment_that_finished_unrecorded_is_recorded_by_the_next_run(self):
        self.quietly('prepare')
        self.tool().keep(enrolling={'time': '2026-11-09T12:00:00+00:00', 'microsoft': True})
        self.machine('sbctl', 'enroll-keys', '--microsoft')  # then the terminal closed
        self.assertTrue(any('was not recorded as done' in p for p in self.check()[1]))
        changed, _, _ = self.quietly('enroll', True)
        self.assertFalse(changed)
        record = json.loads((self.state / 'secure-boot.json').read_text())
        self.assertNotIn('enrolling', record)
        self.assertTrue(record['enrolled']['microsoft'])
        self.assertEqual(self.check()[1], [])

    def test_enrolment_names_the_certificates_it_replaces(self):
        self.quietly('prepare')
        self.machine.firmware = {'PK': [], 'KEK': [(b'Vendor KEK', 'Vendor KEK')], 'DB': [(b'Vendor DB', 'Vendor DB')]}
        _, _, err = self.quietly('enroll', True)
        self.assertIn('no longer trust Vendor DB, Vendor KEK', err)

    def test_enrolling_over_microsofts_and_this_machines_keys_names_none_of_them(self):
        self.quietly('prepare')
        self.machine.firmware = {
            'PK': [],
            'KEK': [(self.machine.own['KEK'], 'own KEK'), (b'ms', MICROSOFT['KEK'][0])],
            'DB': [(b'ms', MICROSOFT['DB'][0])],
        }
        self.assertEqual(self.quietly('enroll', True)[2], '')

    def test_changing_whether_microsofts_keys_are_there_needs_setup_mode(self):
        for microsoft in (True, False):
            with self.subTest(microsoft=microsoft):
                self.setUp()
                self.set_up(microsoft)
                held = f"it holds these keys {'with' if microsoft else 'without'} Microsoft's"
                self.assertRefusedUnchanged('enroll', not microsoft, message=held)
                self.machine.set_flags(secure_boot=False, setup=True)
                self.assertTrue(self.quietly('enroll', not microsoft)[0])

    def test_a_disk_unlocked_by_the_tpm_is_warned_about(self):
        self.machine.host('etc/crypttab').write_text('cryptroot /dev/nvme0n1p2 none tpm2-device=auto\n')
        self.quietly('prepare')
        _, _, err = self.quietly('enroll', True)
        self.assertIn('systemd-cryptenroll', err)
        tool = self.tool()
        tool.check()
        self.assertTrue(any('unlocks with the TPM' in note for note in tool.notes))

    def test_a_repeated_enrolment_writes_no_keys_again(self):
        self.quietly('prepare')
        self.quietly('enroll', True)
        # Some firmware reports Setup Mode until the next start; that is no reason to enrol again.
        self.machine.set_flags(secure_boot=False, setup=True)
        changed, notes, _ = self.quietly('enroll', True)
        self.assertFalse(changed)
        self.assertEqual(len(self.enrolments()), 1)
        self.assertIn('the firmware already holds these keys; nothing was enrolled', notes)

    def test_the_command_line_keeps_microsofts_keys_unless_told_not_to(self):
        asked = []

        class Recorder:
            def __init__(self, *arguments):
                self.notes = []

            def enroll(self, with_microsoft):
                asked.append(with_microsoft)
                return True

        main = SCRIPT['main']
        with (
            mock.patch.dict(main.__globals__, {'SecureBoot': Recorder}),
            mock.patch('os.geteuid', return_value=0),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            for argv in (['--enroll'], ['--enroll', '--microsoft'], ['--enroll', '--no-microsoft']):
                main(argv)
        self.assertEqual(asked, [True, True, False])

    def test_every_enrolment_is_one_of_the_two_allowed_commands(self):
        for microsoft in (True, False):
            with self.subTest(microsoft=microsoft):
                self.setUp()
                self.set_up(microsoft)
                self.assertIn(
                    self.enrolments(), ([('sbctl', 'enroll-keys', '--microsoft')], [('sbctl', 'enroll-keys')])
                )


class CheckTests(SecureBootCase):
    def test_a_fresh_machine_has_nothing_set_up_and_no_problems(self):
        report, problems = self.check()
        self.assertEqual(problems, [])
        self.assertIn('Secure Boot: off; Setup Mode: on', report)
        self.assertIn('Keys: none yet; --prepare creates them', report)
        self.assertIn("Kernel images: signed in place by sbctl's mkinitcpio hook", report)
        self.assertIn('Hibernation: this boot has no resume device', report)

    def test_a_set_up_machine_with_hibernation(self):
        self.set_up()
        self.machine.host('sys/power/resume').write_text('253:0\n')
        self.machine.host('sys/power/resume_offset').write_text('533760\n')
        report, problems = self.check()
        self.assertEqual(problems, [])
        self.assertIn('Secure Boot: on; Setup Mode: off', report)
        self.assertIn("Firmware keys: this machine's; also Microsoft", report)
        self.assertIn('Loader: signed, with limine.conf enrolled', report)
        self.assertIn('Boot files: 3 hashed and matching', report)  # the wallpaper, the kernel, the initramfs
        self.assertIn("(Shaffy OS's lines)", report)
        self.assertIn('Kernel lockdown: none', report)
        self.assertIn('Hibernation: resumes from 253:0 at offset 533760; lockdown none', report)
        self.assertIn('Recorded: enrolled', report)

    def test_the_check_changes_nothing(self):
        self.set_up()
        before, state = self.machine.files(), self.state_files()
        self.machine.calls.clear()
        self.check()
        self.assertEqual((self.machine.writes(), self.machine.files(), self.state_files()), ([], before, state))

    def test_a_file_on_another_volume_needs_a_hash_as_well(self):
        found = self.tool().hashes(
            '/A\nprotocol: linux\npath: fslabel(DATA):/vmlinuz\n'
            f'module_path: fslabel(DATA):/initramfs#{"ab" * 64}\n'
            '/B\nprotocol: efi\npath: fslabel(DATA):/EFI/other.efi\n'
        )
        self.assertEqual(found['missing'], ['fslabel(DATA):/vmlinuz'])
        self.assertEqual(found['elsewhere'], [f'fslabel(DATA):/initramfs#{"ab" * 64}'])

    def test_each_file_an_entry_names_is_checked_whatever_comes_before_it(self):
        good = b2(self.machine.host('boot/limine-splash.png').read_bytes())
        outside = self.machine.host('etc/default/limine')
        found = self.tool().hashes(
            f'wallpaper: fslabel(DATA):/w.png\nterm_font: boot():/none\n#path: boot():/commented\n'
            '/A\nprotocol: efi\npath: boot():/EFI/other.efi\nmodule_path: boot():/limine-splash.png\n'
            f'/B\nprotocol: linux\npath: boot():/limine-splash.png#{good}\nmodule_path: boot():/gone#{good}\n'
            f'dtb_path: boot():/../etc/default/limine#{b2(outside.read_bytes())}\n'
        )
        self.assertEqual(
            found,
            {
                'files': ['/boot/limine-splash.png'] * 2,
                'hashed': [f'boot():/limine-splash.png#{good}'],
                'missing': ['boot():/limine-splash.png'],
                'wrong': [f'boot():/gone#{good}', f'boot():/../etc/default/limine#{b2(outside.read_bytes())}'],
                'cosmetic': ['boot():/none'],
                'elsewhere': ['fslabel(DATA):/w.png'],
            },
        )

    def test_a_firmware_that_lacks_one_of_this_machines_keys_is_not_this_machines(self):
        for database in ('PK', 'KEK', 'DB'):
            with self.subTest(database):
                self.setUp()
                self.set_up()
                self.machine.firmware[database] = [(b'other', 'Other')]
                self.assertIn("Firmware keys: not this machine's", self.check()[0])

    def test_a_loader_that_sbctl_cannot_read_is_not_signed(self):
        self.set_up()

        def torn(*command):
            if command[:2] == ('sbctl', 'verify'):
                raise RuntimeError('sbctl verify failed: EOF')
            return self.machine(*command)

        self.assertIs(SecureBoot(self.root, torn, self.state).signed('/boot/EFI/limine/limine_x64.efi'), False)
        other = json.dumps([{'file_name': '/boot/other.efi', 'is_signed': 1}])
        self.assertFalse(SecureBoot(self.root, lambda *command: other, self.state).signed('/boot/loader.efi'))

    def test_an_unsigned_limine_fallback_is_a_note(self):
        self.set_up()
        self.machine.host('boot/EFI/BOOT').mkdir(parents=True)
        self.machine.host('boot/EFI/BOOT/BOOTX64.EFI').write_bytes(LOADER)
        tool = self.tool()
        self.assertEqual(tool.check()[1], [])
        self.assertTrue(any('fallback loader' in note for note in tool.notes))

    def test_what_would_stop_the_boot_is_a_problem(self):
        kernel = f'boot/{MACHINE_ID}/{KERNEL}/vmlinuz-{KERNEL}'
        cases = {
            'does not match its hash': lambda m: m.host(kernel).write_text('MZ kernel, changed'),
            'is not signed': lambda m: m.host('boot/EFI/limine/limine_x64.efi').write_bytes(LOADER),
            'does not hold the checksum': lambda m: m.host('boot/limine.conf').write_text(
                m.host('boot/limine.conf').read_text() + '\ntimeout: 3\n'
            ),
            'limine.conf is missing': lambda m: m.host('boot/limine.conf').unlink(),
            'does not set ENABLE_ENROLL_LIMINE_CONFIG=yes': lambda m: (
                m.host('etc/limine-entry-tool.conf').write_text(
                    ''.join(f'{k}={v}\n' for k, v in SCRIPT['SETTINGS'].items())
                ),
                m.host('etc/default/limine').write_text(DEFAULTS),
            ),
            'sbctl signs': lambda m: m.database.append({'file': f'/{kernel}', 'output_file': f'/{kernel}'}),
            'turns hibernation off': lambda m: (
                m.host('sys/kernel/security/lockdown').write_text('none [integrity] confidentiality\n'),
                m.host('sys/power/resume').write_text('253:0\n'),
            ),
            '(none) turns hibernation off': lambda m: (
                m.host('sys/power/disk').write_text('[disabled]\n'),
                m.host('sys/power/resume').write_text('253:0\n'),
            ),
            'malformed': lambda m: m.host('etc/default/limine').write_text(SCRIPT['END'] + SCRIPT['BEGIN']),
            'fslabel(DATA):/vmlinuz without a hash': lambda m: m.host('boot/limine.conf').write_text(
                m.host('boot/limine.conf').read_text() + '\n/Other\nprotocol: linux\npath: fslabel(DATA):/vmlinuz\n'
            ),
        }
        for problem, breaker in cases.items():
            with self.subTest(problem=problem):
                self.setUp()
                self.set_up()
                breaker(self.machine)
                self.assertTrue(any(problem in p for p in self.check()[1]), self.check()[1])

    def test_windows_without_microsofts_keys_is_a_problem(self):
        for name, change in {
            'its files and its entry': lambda m: None,
            'its files': lambda m: setattr(m, 'windows', False),
            'its entry': lambda m: m.host('boot/EFI/Microsoft/Boot/bootmgfw.efi').unlink(),
        }.items():
            with self.subTest(name):
                self.setUp(windows=True)
                change(self.machine)
                self.quietly('prepare')
                self.assertFalse(any('refuses Windows' in p for p in self.check()[1]))
                self.machine.firmware = {
                    db: [(self.machine.own[db], f'own {db}')] for db in ('PK', 'KEK', 'DB')
                }  # as if enrolled by hand without them
                self.assertTrue(any('refuses Windows' in p for p in self.check()[1]))

    def test_windows_raises_no_alarm_where_it_starts_or_is_not_there(self):
        for windows, microsoft in ((True, True), (False, False)):
            with self.subTest(windows=windows, microsoft=microsoft):
                self.setUp(windows=windows)
                self.set_up(microsoft)
                self.assertEqual(self.check()[1], [])

    def test_the_report_of_a_machine_without_a_part_of_it(self):
        self.setUp(fwupd=True)
        self.machine.host('etc/fwupd/fwupd.conf').write_text('')
        report = self.check()[0]
        self.assertIn('Firmware keys: none', report)
        self.assertIn('fwupd: its EFI program not signed; with shim', report)
        self.machine.vendor_keys()
        self.machine.set_flags(secure_boot=True, setup=False)
        tool = self.tool()
        self.assertIn(
            "Firmware keys: not this machine's; also Vendor DB, Vendor KEK, Vendor Platform Key", tool.check()[0]
        )
        self.assertTrue(any("on with keys that are not this machine's" in note for note in tool.notes))
        self.assertTrue(any('cannot install firmware capsules' in note for note in tool.notes))
        self.machine.host('usr/bin/sbctl').unlink()
        self.assertIn('Keys: sbctl is not installed', self.check()[0])
        shutil.rmtree(self.machine.host('sys/firmware/efi'))
        self.assertEqual(self.check(), ('Secure Boot: none, the machine did not start through UEFI', []))

    def test_a_set_up_machine_has_no_notes(self):
        self.setUp(fwupd=True)
        self.set_up()
        self.machine.host('boot/EFI/BOOT').mkdir(parents=True)
        self.machine.host('boot/EFI/BOOT/BOOTX64.EFI').write_bytes(b'MZ another loader')
        tool = self.tool()
        self.assertEqual((tool.check()[1], tool.notes), ([], []))

    def test_the_commands_exit_status_tells_a_problem(self):
        main = SCRIPT['main']

        def status(*argv, problems=()):
            tool = mock.Mock(notes=['note'])
            tool.check.return_value = ['line'], list(problems)
            tool.prepare.return_value = tool.enroll.return_value = True
            with (
                mock.patch.dict(main.__globals__, {'SecureBoot': lambda *_: tool}),
                mock.patch('os.geteuid', return_value=0),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                result = main(list(argv))
            return result, [call[0] for call in tool.method_calls], out.getvalue()

        self.assertEqual(status()[:2], (0, ['check']))
        found = status('--check', problems=['the loader is not signed'])
        self.assertEqual(found[:2], (1, ['check']))
        self.assertIn('problem: the loader is not signed', found[2])
        self.assertEqual(status('--prepare')[:2], (0, ['prepare']))
        self.assertEqual(status('--enroll')[:2], (0, ['enroll']))

    def test_the_wallpaper_without_a_hash_is_only_a_note(self):
        tool = self.tool()
        self.assertEqual(tool.check()[1], [])
        self.assertTrue(any('limine-splash.png has no matching hash' in note for note in tool.notes))


class FwupdTests(SecureBootCase):
    def test_prepare_signs_fwupd_registers_it_and_turns_shim_off(self):
        self.setUp(fwupd=True)
        self.quietly('prepare')
        efi = '/usr/lib/fwupd/efi/fwupdx64.efi'
        self.assertEqual(
            [c for c in self.machine.calls if c[:2] == ('sbctl', 'sign')],
            [('sbctl', 'sign', '-s', '-o', efi + '.signed', efi)],
        )
        self.assertTrue(self.machine.signed(efi + '.signed'))
        self.assertTrue(self.read('etc/fwupd/fwupd.conf').startswith('[fwupd]\n# use `man 5 fwupd.conf`'))
        self.assertIn(
            SCRIPT['BEGIN'] + '[uefi_capsule]\nDisableShimForSecureBoot=true\n' + SCRIPT['END'],
            self.read('etc/fwupd/fwupd.conf'),
        )
        self.assertIn('fwupd: its EFI program signed; without shim', self.check()[0])
        self.machine.calls.clear()
        self.assertFalse(self.quietly('prepare')[0])
        self.assertEqual(self.machine.writes(), [])

    def test_fwupds_program_is_signed_again_when_it_is_not_as_prepare_left_it(self):
        signed = '/usr/lib/fwupd/efi/fwupdx64.efi.signed'
        for name, change in {
            'gone': lambda m: m.host(signed).unlink(),
            'unsigned': lambda m: m.host(signed).write_bytes(b'MZ fwupd, newer'),
            'not registered': lambda m: m.database.clear(),
            'registered elsewhere': lambda m: m.database[0].update(output_file='/elsewhere'),
        }.items():
            with self.subTest(name):
                self.setUp(fwupd=True)
                self.quietly('prepare')
                change(self.machine)
                self.machine.calls.clear()
                self.assertTrue(self.quietly('prepare')[0])
                self.assertEqual([c[:2] for c in self.machine.writes()], [('sbctl', 'sign')])
                self.assertTrue(self.machine.signed(signed))

    def test_fwupds_files_are_copied_before_they_change(self):
        self.setUp(fwupd=True)
        signed, config = 'usr/lib/fwupd/efi/fwupdx64.efi.signed', 'etc/fwupd/fwupd.conf'
        self.machine.host(signed).write_bytes(b'MZ fwupd, signed by someone else')
        before = self.machine.files()
        self.quietly('prepare')
        (copies,) = self.state.glob('before-*')
        for name in (signed, config):
            self.assertNotEqual(self.machine.host(name).read_bytes(), before[name][0], name)
            self.assertEqual((copies / name).read_bytes(), before[name][0], name)

    def test_a_missing_fwupd_configuration_is_made_as_its_package_would(self):
        self.setUp(fwupd=True)
        self.machine.host('etc/fwupd/fwupd.conf').unlink()
        self.quietly('prepare')
        self.assertEqual(stat.S_IMODE(self.machine.host('etc/fwupd/fwupd.conf').stat().st_mode), 0o640)

    def test_the_shim_setting_counts_only_in_its_section(self):
        self.setUp(fwupd=True)
        self.machine.host('etc/fwupd/fwupd.conf').write_text('[fwupd]\nDisableShimForSecureBoot=true\n')
        self.quietly('prepare')
        self.assertIn('[uefi_capsule]\nDisableShimForSecureBoot=true\n', self.read('etc/fwupd/fwupd.conf'))
        self.assertIn('fwupd: its EFI program signed; without shim', self.check()[0])

    def test_without_fwupd_nothing_else_is_signed(self):
        self.quietly('prepare')
        self.assertEqual([c for c in self.machine.calls if c[:2] == ('sbctl', 'sign')], [])
        self.assertFalse(self.machine.host('etc/fwupd').exists())


class CommandTests(unittest.TestCase):
    def test_a_failed_command_says_what_it_printed(self):
        self.assertEqual(SCRIPT['run']('sh', '-c', 'echo $LC_ALL'), 'C\n')
        with self.assertRaisesRegex(RuntimeError, 'sh -c .* failed with status 3:\\nwhy'):
            SCRIPT['run']('sh', '-c', 'echo why >&2; exit 3')


class ManagedLinesTests(unittest.TestCase):
    SETTINGS, BODY = {'KEY': 'yes'}, 'KEY=yes\n'

    def block(self, text):
        return SCRIPT['with_block'](text, '/etc/example', self.SETTINGS, self.BODY)

    def test_the_block_goes_after_what_is_there_and_stays_one(self):
        once = self.block('ESP_PATH="/boot"\n')
        self.assertEqual(once, 'ESP_PATH="/boot"\n\n' + SCRIPT['BEGIN'] + 'KEY=yes\n' + SCRIPT['END'])
        self.assertEqual(self.block(once), once)
        stale = once.replace('KEY=yes', 'KEY=no')
        self.assertEqual(self.block(stale + 'LATER=1\n'), once + 'LATER=1\n')

    def test_a_setting_outside_the_block_is_kept_when_alike_and_refused_when_not(self):
        self.assertEqual(self.block('KEY=yes\n'), 'KEY=yes\n')
        self.assertEqual(self.block('KEY="yes"\n'), 'KEY="yes"\n')
        with self.assertRaisesRegex(RuntimeError, 'sets KEY=no outside'):
            self.block('KEY=no\n')
        self.assertIn(SCRIPT['BEGIN'], self.block('# KEY=no\n'))

    def test_malformed_markers_are_refused(self):
        begin, end = SCRIPT['BEGIN'], SCRIPT['END']
        for text in (begin, end, end + begin, begin + end + begin + end, begin + begin + end):
            with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, 'malformed'):
                self.block(text)

    def test_the_kernel_hook_overrides_sbctls_and_only_exits(self):
        text = SCRIPT['KERNEL_HOOK_TEXT']
        self.assertEqual(SCRIPT['KERNEL_HOOK'], '/etc/initcpio/post/sbctl')  # the name of sbctl's own hook
        self.assertTrue(text.startswith('#!/bin/sh\n# Managed by Shaffy OS'))
        self.assertEqual([line for line in text.splitlines() if not line.startswith('#')], ['exit 0'])
        self.assertTrue(SCRIPT['inert'](text))
        self.assertTrue(SCRIPT['inert']('#!/bin/bash\n# Another tool.\n\nexit 0\n'))
        self.assertFalse(SCRIPT['inert']('#!/usr/bin/bash\nsbctl sign "$1"\n'))
        self.assertFalse(SCRIPT['inert']('exit 0\n'))


if __name__ == '__main__':
    unittest.main()
