"""The three scripts that change how the machine starts, stopped at every command and every write, by a power
cut and by a failure: whatever is left must still start, and the next run must finish the work.

Each runs against its own test's fake CachyOS, here with a boot partition that behaves as Limine's tools
leave it at each moment: limine-reset-enroll and limine-enroll-config write the loader in place, and
limine-mkinitcpio replaces the images of one kernel after the other."""

import contextlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: F401
from interruptions import Interruptions
import test_boot_splash
import test_hibernation
import test_secure_boot
from test_secure_boot import LOADER, SIGNATURE, b2

KERNELS = ('linux-cachyos', 'linux-cachyos-lts')
MACHINE_ID = '0123456789abcdef0123456789abcdef'
ENROLLED = 'ENABLE_ENROLL_LIMINE_CONFIG=yes\nENABLE_VERIFICATION=yes\nENABLE_UKI=no\n'
LOADERS = ('boot/EFI/limine/limine_x64.efi', 'boot/EFI/BOOT/BOOTX64.EFI')


def starts(root, secure_boot):
    """The entries that start from the boot partition as it is, as the firmware and Limine 12 decide: the
    firmware passes over a loader that is torn, or unsigned while Secure Boot is on, for the fallback one; a
    loader with a checksum refuses any other limine.conf, Secure Boot or not; and an entry needs its files
    whole, with the hashes that limine.conf gives them."""

    def read(name):
        path = root / name
        return path.read_bytes() if path.is_file() else b''

    for name in LOADERS:
        loader, _, signature = read(name).partition(SIGNATURE)
        if len(loader) != len(LOADER) or (secure_boot and not signature):
            continue
        conf, checksum = read('boot/limine.conf'), loader[-129:-1].decode()
        if checksum not in ('0' * 128, b2(conf)):
            return []
        found = []
        for title, *lines in (block.splitlines() for block in re.split(r'(?m)^ *//(?!/)', conf.decode())[1:]):
            files = [line.split('boot():/', 1)[1].split('#') for line in lines if 'path: boot():/' in line]
            if files and all(b2(read(f'boot/{file}')) == digest for file, digest in files):
                found.append(title)
        return found
    return []


class BootPartition:
    """Limine's part of a fake CachyOS: a clean loader, its unsigned copy as the firmware's fallback, and
    limine.conf with two kernels."""

    builds = 0

    def image(self, kernel):
        """What mkinitcpio builds: no two images are alike."""
        return f'initramfs of {kernel}, build {self.builds}'

    def parameters(self, kernel):
        return 'quiet splash rw rootflags=subvol=/@'

    def loader(self):
        return self.root / LOADERS[0]

    def partition(self):
        for name in LOADERS:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_bytes(LOADER)
        self.rebuild()

    def rebuild(self):
        self.builds += 1
        self.reset_loader()
        for kernel in KERNELS:
            folder = self.root / 'boot' / MACHINE_ID / kernel
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'initramfs').write_text(self.image(kernel))
            (folder / 'vmlinuz').write_text(f'MZ {kernel}')
            self.entries(kernel)
        self.enrol_loader()

    def entries(self, rebuilt):
        """limine-entry-tool: the entry of one kernel anew, and limine.conf replaced whole."""
        conf = self.root / 'boot/limine.conf'
        old = conf.read_text() if conf.exists() else 'timeout: 5\nwallpaper: boot():/limine-splash.png\n'
        top, *entries = re.split(r'(?m)^(?=/\+| *//)', old)
        kept = {entry.split()[0].strip('/'): entry for entry in entries}
        kept['+CachyOS'] = f'/+CachyOS\ncomment: machine-id={MACHINE_ID}\n'
        lines = [f'  //{rebuilt}', f'  comment: kernel-id={rebuilt}', '  protocol: linux']
        for option, name in (('path', 'vmlinuz'), ('module_path', 'initramfs')):
            file = f'{MACHINE_ID}/{rebuilt}/{name}'
            lines.append(f'  {option}: boot():/{file}#{b2((self.root / "boot" / file).read_bytes())}')
        kept[rebuilt] = '\n'.join([*lines, f'  cmdline: {self.parameters(rebuilt)}', ''])
        new = conf.with_name('limine.conf.tmp')
        new.write_text(top + ''.join(kept[name] for name in ('+CachyOS', *KERNELS) if name in kept))
        new.replace(conf)

    def reset_loader(self):
        """limine-reset-enroll, as it unpacks the clean loader over the old one."""
        if self.loader().read_bytes() != LOADER:
            self.loader().write_bytes(LOADER)

    def enrol_loader(self):
        """limine-enroll-config: a clean loader, then limine.conf's checksum in it, then sbctl's signature."""
        self.reset_loader()
        loader = LOADER
        if 'ENABLE_ENROLL_LIMINE_CONFIG=yes' in (self.root / 'etc/default/limine').read_text():
            loader = LOADER.replace(b'0' * 128, b2((self.root / 'boot/limine.conf').read_bytes()).encode())
            self.loader().write_bytes(loader)
        if self.signature():
            self.loader().write_bytes(loader + SIGNATURE + self.signature())


class InterruptionCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.state = Path(directory.name, 'root'), Path(directory.name, 'state')
        self.root.mkdir()
        self.state.mkdir()

    def interruptions(self, **options):
        return Interruptions(self.machine, self.root, self.state, **options)

    def assertStarts(self, step):
        """It starts as it is, or after Secure Boot is turned off; return whether that is needed."""
        everything = starts(self.root, secure_boot=False)
        self.assertTrue(everything, f'nothing starts after: {step}')
        return not starts(self.root, secure_boot=True)


# Secure Boot.


class SecureBootMachine(BootPartition, test_secure_boot.FakeMachine):
    def __init__(self, root):
        super().__init__(root)
        self.partition()

    def regenerate(self):
        if self.loader().is_file():
            self.rebuild()

    def enrol_config(self):
        self.enrol_loader()

    def reset_enrolment(self):
        self.reset_loader()

    def signature(self):
        return self.own and self.own['DB']


class SecureBootTests(InterruptionCase):
    # The steps in which the loader has no signature, because CachyOS's tools take it off before limine.conf
    # changes: with Secure Boot on, the machine starts again only once Secure Boot is turned off.
    UNSIGNED = ('limine-reset-enroll: ', 'limine-enroll-config: ', 'limine-mkinitcpio: ', 'os.', 'open /boot/')

    def setUp(self):
        super().setUp()
        self.machine = SecureBootMachine(self.root)

    def step(self, name, *arguments, runner=None):
        tool = test_secure_boot.SecureBoot(self.root, runner or self.machine, self.state)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            getattr(tool, name)(*arguments)

    def check(self):
        return test_secure_boot.SecureBoot(self.root, self.machine, self.state).check()[1]

    def set_up(self):
        self.step('prepare')
        self.step('enroll', True)
        self.machine.set_flags(secure_boot=True, setup=False)

    def new_wallpaper(self):
        self.set_up()
        self.machine.host('boot/limine-splash.png').write_text('another png')

    def lost_settings(self):
        """Another run after enrolment, with everything to do again but the keys."""
        self.new_wallpaper()
        self.machine.host(test_secure_boot.SCRIPT['KERNEL_HOOK']).unlink()
        self.machine.host('etc/default/limine').write_text(test_secure_boot.DEFAULTS)
        self.machine.regenerate()

    SITUATIONS = (('a first preparation', None), ('a new wallpaper', new_wallpaper), ('lost settings', lost_settings))

    def situations(self):
        for name, arrange in self.SITUATIONS:
            with self.subTest(name):
                SecureBootTests.setUp(self)
                if arrange:
                    arrange(self)
                yield name, bool(arrange)

    def test_after_a_power_cut_the_machine_starts_and_the_next_prepare_finishes(self):
        for name, enrolled in self.situations():
            interruptions, earlier = self.interruptions(), set(self.state.glob('before-*'))
            before = {path: held for path, held in interruptions.start[0].items() if path.startswith(str(self.root))}
            for cut in interruptions.cuts(lambda run=interruptions: self.step('prepare', runner=run)):
                with self.subTest(name, step=cut.step):
                    interruptions.restore(cut.files, cut.machine)
                    turn_off = self.assertStarts(cut.step)
                    if enrolled and turn_off:
                        self.assertTrue(cut.step.startswith(self.UNSIGNED), cut.step)
                        self.machine.set_flags(secure_boot=False, setup=False)
                    if any(cut.files.get(path) != held for path, held in before.items()) and cut.step != 'the end':
                        self.assertTrue(any('--prepare' in problem for problem in self.check()), self.check())
                    for copies in set(self.state.glob('before-*')) - earlier:
                        for copied in (path for path in copies.rglob('[!.]*') if path.is_file()):
                            original = before[str(self.root / copied.relative_to(copies))]
                            self.assertEqual(copied.read_bytes(), original[2], f'a torn copy of {copied.name}')
                    self.step('prepare')
                    self.assertEqual(self.check(), [])
                    self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))

    def test_after_a_failure_the_machine_starts_and_the_next_prepare_finishes(self):
        for name, enrolled in self.situations():
            interruptions = self.interruptions()
            for step, error in interruptions.failures(lambda run=interruptions: self.step('prepare', runner=run)):
                with self.subTest(name, step=step):
                    turn_off = self.assertStarts(step)
                    if enrolled and turn_off:
                        # Only a failed rebuild cannot be put back, and then the message says what to do.
                        self.assertTrue(step.startswith('limine-mkinitcpio: '), step)
                        self.assertIn('turn Secure Boot off', str(error))
                    self.step('prepare')
                    self.assertEqual(self.check(), [])
                    self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))

    def test_with_a_full_disk_the_machine_still_starts(self):
        for name, _ in self.situations():
            interruptions = self.interruptions()
            for step, _ in interruptions.failures(
                lambda run=interruptions: self.step('prepare', runner=run), lasting=True
            ):
                with self.subTest(name, step=step):
                    self.assertStarts(step)

    def test_an_interrupted_enrolment_keeps_a_loader_the_firmware_starts(self):
        self.step('prepare')
        interruptions = self.interruptions(whole=('sbctl enroll-keys',))  # the firmware keeps a variable whole
        for cut in interruptions.cuts(lambda: self.step('enroll', True, runner=interruptions)):
            with self.subTest(step=cut.step):
                interruptions.restore(cut.files, cut.machine)
                self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))
                self.step('enroll', True)
                self.assertEqual(self.check(), [])
        for step, _ in interruptions.failures(lambda: self.step('enroll', True, runner=interruptions)):
            with self.subTest(step=step):
                self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))
                self.step('enroll', True)
                self.assertEqual(self.check(), [])


# Hibernation and the boot splash, which an apply runs.


class ManagedMachine(BootPartition):
    """What the two other fakes share here: Secure Boot set up, and sbctl answering from the loader."""

    def prepare(self):
        for name in (*test_hibernation.BOOT_HOOKS, 'usr/bin/sbctl'):
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text('#!/bin/sh\n')
            (self.root / name).chmod(0o755)
        default = self.root / 'etc/default/limine'
        default.parent.mkdir(parents=True, exist_ok=True)
        default.write_text((default.read_text() if default.exists() else 'ESP_PATH="/boot"\n') + ENROLLED)
        self.partition()

    def signature(self):
        return b'our key'

    def sbctl(self, command):
        self.signed = SIGNATURE in self.loader().read_bytes()
        return super().sbctl(command)


class HibernationMachine(ManagedMachine, test_hibernation.FakeMachine):
    def __init__(self, root):
        super().__init__(root)
        (root / 'boot/limine.conf').unlink()
        self.prepare()

    def regenerate(self):
        if self.loader().is_file():
            self.rebuild()
        else:
            super().regenerate()

    def parameters(self, kernel):
        self.cmdlines[kernel] = self.cmdline(kernel)
        return self.cmdlines[kernel]


class HibernationTests(InterruptionCase):
    # They stand for mounts, swap and a subvolume, which are there or not.
    WHOLE = ('mount', 'umount', 'swapon', 'swapoff', 'btrfs subvolume')

    def setUp(self):
        super().setUp()
        self.machine = HibernationMachine(self.root)

    def converge(self, size, runner=None):
        return test_hibernation.SCRIPT['converge'](
            size,
            self.state,
            True,
            run=runner or self.machine,
            root=self.root,
            free=lambda path: 9 * test_hibernation.GIB,
        )

    def outcome(self):
        """What a finished run leaves, whatever came before it: no copies, and no images, which differ."""
        names = ('etc/fstab', 'etc/default/limine', test_hibernation.DROPIN)
        record = self.state / 'hibernation.json'
        return (
            [(self.root / name).read_text() if (self.root / name).exists() else None for name in names],
            re.findall('cmdline: .*', (self.root / 'boot/limine.conf').read_text()),
            json.loads(record.read_text()) if record.exists() else None,
            self.machine.swaps,
        )

    def replacing_default(self):
        default = self.root / 'etc/default/limine'
        default.write_text(default.read_text().replace('[default]+=', '[default]='))

    def configured(self):
        self.converge(1)
        self.machine.reboot()

    SITUATIONS = (('set up', None, 1), ('set up over a = line', replacing_default, 1), ('remove', configured, None))

    def situations(self):
        for name, arrange, size in self.SITUATIONS:
            with self.subTest(name):
                HibernationTests.setUp(self)
                if arrange:
                    arrange(self)
                error = lambda command: subprocess.CalledProcessError(1, command, '', 'injected')  # noqa: E731
                interruptions = self.interruptions(error=error, whole=self.WHOLE)
                self.converge(size)
                self.machine.reboot()
                expected = self.outcome()
                interruptions.reset()
                yield name, size, interruptions, expected

    def assertUsable(self, step):
        self.assertStarts(step)
        fstab = (self.root / 'etc/fstab').read_text()
        self.assertTrue(fstab.startswith(test_hibernation.FSTAB.rstrip('\n')), f'fstab after: {step}')
        for line in re.findall('cmdline: (.*)', (self.root / 'boot/limine.conf').read_text()):
            self.assertLessEqual(set(test_hibernation.BASE.split()), set(line.split()), f'after: {step}')

    def test_after_a_power_cut_the_machine_starts_and_the_next_apply_finishes(self):
        for name, size, interruptions, expected in self.situations():
            for cut in interruptions.cuts(lambda run=interruptions, size=size: self.converge(size, run)):
                with self.subTest(name, step=cut.step):
                    interruptions.restore(cut.files, cut.machine)
                    self.assertUsable(cut.step)
                    self.machine.reboot()
                    self.converge(size)
                    self.machine.reboot()
                    self.assertEqual(self.outcome(), expected)
                    self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))

    def test_after_a_failure_the_machine_starts_and_the_next_apply_finishes(self):
        for name, size, interruptions, expected in self.situations():
            for step, error in interruptions.failures(lambda run=interruptions, size=size: self.converge(size, run)):
                with self.subTest(name, step=step):
                    self.assertUsable(step)
                    if not starts(self.root, secure_boot=True):
                        self.assertIn('turn Secure Boot off', str(error))
                    self.converge(size)
                    self.machine.reboot()
                    self.assertEqual(self.outcome(), expected)
                    self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))

    def test_a_drop_in_that_a_stopped_run_did_not_check_never_reaches_the_entries(self):
        """Only writing the drop-in shows that the entry tool loses the rest of the command line with it."""
        machine, cmdline = self.machine, self.machine.cmdline
        dropin = self.root / test_hibernation.DROPIN
        machine.cmdline = lambda kernel: ' '.join(test_hibernation.OURS) if dropin.exists() else cmdline(kernel)
        interruptions = self.interruptions(whole=self.WHOLE)

        def refused(runner=None):
            with self.assertRaisesRegex(RuntimeError, 'the drop-in is put back'):
                self.converge(1, runner)

        cuts = interruptions.cuts(lambda: refused(interruptions))
        self.assertTrue([cut for cut in cuts if str(dropin) in cut.files])
        for cut in cuts:
            with self.subTest(step=cut.step):
                interruptions.restore(cut.files, cut.machine)
                machine.reboot()
                refused()
                self.assertUsable(cut.step)


class SplashMachine(ManagedMachine, test_boot_splash.FakeMachine):
    def __init__(self, root):
        super().__init__(root)
        self.prepare()

    def __call__(self, *command):
        if command == ('limine-mkinitcpio',):
            self.calls.append(command)
            self.rebuild()
            return ''
        return super().__call__(*command)

    def image(self, kernel):
        folder = self.root / test_boot_splash.THEMES / self.selected()
        content = b''.join(name.encode() + data for name, data in test_boot_splash.tree(folder).items())
        return f'{super().image(kernel)}: {self.selected()} {b2(content)}'


class SplashTests(InterruptionCase):
    def setUp(self):
        super().setUp()
        self.machine = SplashMachine(self.root)

    def converge(self, theme, runner=None):
        splash = test_boot_splash.SCRIPT['Splash'](
            self.root, self.state, True, runner or self.machine, test_boot_splash.THEME
        )
        splash.converge(theme)

    def outcome(self):
        """The selection, and the theme in each image, whichever build it is."""
        images = [(self.root / 'boot' / MACHINE_ID / kernel / 'initramfs').read_text() for kernel in KERNELS]
        record = json.loads((self.state / 'boot-splash.json').read_text())
        return self.machine.selected(), [image.split(': ')[1] for image in images], record

    def old_theme(self):
        """An earlier release's theme, with a file that this one does not have."""
        self.converge('shaffy-os')
        folder = self.root / test_boot_splash.THEMES / 'shaffy-os'
        (folder / 'watermark.png').write_text('an old wordmark')
        (folder / 'retired.png').write_text('retired')
        self.machine.rebuild()

    def another_theme(self):
        """A theme that the supplement named, and that Shaffy OS did not bring."""
        (self.root / 'etc/plymouth/plymouthd.conf').write_text('[Daemon]\nTheme=custom\n')
        self.converge('custom')
        self.machine.rebuild()

    SITUATIONS = (('a first theme', None), ('a new version of it', old_theme), ('in place of another', another_theme))

    def situations(self):
        for name, arrange in self.SITUATIONS:
            with self.subTest(name):
                SplashTests.setUp(self)
                if arrange:
                    arrange(self)
                interruptions = self.interruptions()
                self.converge('shaffy-os')
                expected = self.outcome()
                interruptions.reset()
                yield name, interruptions, expected

    def test_after_a_power_cut_the_machine_starts_and_the_next_apply_finishes(self):
        for name, interruptions, expected in self.situations():
            for cut in interruptions.cuts(lambda run=interruptions: self.converge('shaffy-os', run)):
                with self.subTest(name, step=cut.step):
                    interruptions.restore(cut.files, cut.machine)
                    self.assertStarts(cut.step)
                    self.converge('shaffy-os')
                    self.assertEqual(self.outcome(), expected)
                    self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))

    def test_after_a_failure_the_machine_starts_and_the_next_apply_finishes(self):
        for name, interruptions, expected in self.situations():
            for step, error in interruptions.failures(lambda run=interruptions: self.converge('shaffy-os', run)):
                with self.subTest(name, step=step):
                    self.assertStarts(step)
                    if not starts(self.root, secure_boot=True):
                        self.assertIn('turn Secure Boot off', str(error))
                    self.converge('shaffy-os')
                    self.assertEqual(self.outcome(), expected)
                    self.assertEqual(starts(self.root, secure_boot=True), list(KERNELS))


if __name__ == '__main__':
    unittest.main()
