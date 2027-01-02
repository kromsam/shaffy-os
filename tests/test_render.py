"""Render the managed home for a synthetic user and validate it."""

import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import host_test, vendor_profile
from shaffy import profiles, sandbox
from shaffy.sandbox import RenderError, render

# The public Git defaults every rendered ~/.config/git/config ends with.
GIT_DEFAULTS = (
    '[init]\n    defaultBranch = main\n'
    '# Defaults: rebase local commits on pull, track the remote branch on the first\n'
    '# push, clearer diffs and remembered conflict resolutions.\n'
    '[pull]\n    rebase = true\n[push]\n    autoSetupRemote = true\n'
    '[diff]\n    algorithm = histogram\n    colorMoved = plain\n    mnemonicPrefix = true\n'
    '[rerere]\n    enabled = true\n[branch]\n    sort = -committerdate\n'
    '[tag]\n    sort = -version:refname\n[column]\n    ui = auto\n'
    '[commit]\n    verbose = true\n'
)
GIT_GITHUB = (
    "# GitHub HTTPS remotes authenticate through the GitHub CLI's login, as\n"
    '# `gh auth setup-git` would write it; the empty helper clears any earlier one.\n'
    '[credential "https://github.com"]\n    helper =\n    helper = !/usr/bin/gh auth git-credential\n'
    '[credential "https://gist.github.com"]\n    helper =\n    helper = !/usr/bin/gh auth git-credential\n'
)

# Two synthetic profiles with a fragment for every home tool; both bind Mod+F11, and alice also
# Mod+F12, which the comprehensive fixture's own user.kdl binds too.
PROFILE_MANIFEST = (
    'schema_version: 1\ndescription: Synthetic fragments for every home tool.\noverrides:\n'
    '  niri: niri.kdl\n  fish: shell.fish\n  alacritty: alacritty.toml\n  noctalia: noctalia.toml\n  mise: mise.toml\n'
)
PROFILE_FRAGMENTS = {
    'alice/tools': {
        'niri.kdl': 'binds {\n    Mod+F11 { spawn "true"; }\n    Mod+F12 { spawn "false"; }\n}\n',
        'shell.fish': (
            'function fish_greeting\n    echo alice-greeting\nend\n\nfunction example_profile\n    echo alice\nend\n'
        ),
        'alacritty.toml': '[font]\nsize = 9.0\n',
        'noctalia.toml': '[osd]\nposition = "bottom_center"\n',
        'mise.toml': '[env]\nEXAMPLE_PROFILE = "alice"\n',
    },
    'bob/keys': {
        'niri.kdl': 'binds {\n    Mod+F11 { spawn "false"; }\n}\n',
        'shell.fish': 'function example_profile\n    echo bob\nend\n',
        'alacritty.toml': '[window]\nopacity = 0.9\n',
        'noctalia.toml': '[osd]\nposition = "top_center"\n',
        'mise.toml': '[env]\nEXAMPLE_PROFILE = "bob"\n',
    },
}


def with_profiles(directory, fixture=ROOT / 'tests/fixtures/supplements/comprehensive'):
    """A copy of FIXTURE in DIRECTORY that lists the two synthetic profiles, vendored."""
    supplement = Path(directory) / 'supplement'
    shutil.copytree(fixture, supplement)
    for profile_id, fragments in PROFILE_FRAGMENTS.items():
        vendor_profile(supplement, profile_id, {'profile.yaml': PROFILE_MANIFEST, **fragments})
    with open(supplement / 'config.yaml', 'a') as stream:
        stream.write('profiles:\n' + ''.join(f'  - {profile_id}\n' for profile_id in PROFILE_FRAGMENTS))
    return supplement


DIRECT = os.environ.get('SHAFFY_RENDER_DIRECT') == '1'
TOOLS = ('chezmoi', 'niri', 'noctalia', 'fish', 'xdg-user-dir')


def _unavailable():
    missing = [tool for tool in TOOLS if shutil.which(tool) is None]
    if missing:
        return 'missing ' + ', '.join(missing)
    if DIRECT:
        return ''
    if shutil.which('bwrap') is None:
        return 'missing bwrap'
    probe = subprocess.run(
        [
            'bwrap',
            '--ro-bind',
            '/',
            '/',
            '--dev',
            '/dev',
            '--proc',
            '/proc',
            '--unshare-all',
            '--new-session',
            '--uid',
            '4242',
            '--',
            'true',
        ],
        capture_output=True,
        check=False,
    )
    return '' if probe.returncode == 0 else 'user namespaces are unavailable for bubblewrap'


REASON = _unavailable()


@unittest.skipIf(REASON, f'render sandbox unavailable: {REASON}')
class RenderTests(unittest.TestCase):
    def assertClean(self, result):
        self.assertEqual(result['problems'], [])
        self.assertTrue(result['converged'])
        self.assertGreaterEqual(result['files'], 70)  # the managed home; plugins come from Noctalia

    def test_public_defaults_render_validate_and_converge(self):
        result = render(ROOT, without=True)
        self.assertClean(result)
        if not DIRECT:
            self.assertEqual(result['identity'], '/home/tester|tester|4242|synthetic-host')

    def test_every_home_gets_the_repositorys_agent_skills(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            for skill in sorted((ROOT / '.agents/skills').iterdir()):
                for host in ('.claude', '.codex'):
                    installed = home / host / 'skills' / skill.name / 'SKILL.md'
                    self.assertEqual(installed.read_text(), (skill / 'SKILL.md').read_text(), installed)
                    self.assertIn('AGENTS.md', (home / host / 'skills/shaffy-os/SKILL.md').read_text())

    def test_minimal_example_renders_like_the_defaults(self):
        self.assertClean(render(ROOT, supplement=ROOT / 'supplement.example'))

    def test_public_defaults_preserve_installer_directories_in_any_language(self):
        import tomllib

        for pictures, documents, downloads, videos in (
            ('Images', 'Documents personnels', 'Téléchargements', "Vidéos d'été"),
            ('画像 & 100%', '書類', 'ダウンロード', '動画'),
        ):
            with self.subTest(pictures=pictures), tempfile.TemporaryDirectory() as keep:
                native = (
                    '# Installer-owned; keep comments and unrelated entries\n'
                    f'XDG_PICTURES_DIR="$HOME/{pictures}"\n'
                    f'XDG_DOCUMENTS_DIR="$HOME/{documents}"\n'
                    f'XDG_DOWNLOAD_DIR="$HOME/{downloads}"\n'
                    f'XDG_VIDEOS_DIR="$HOME/{videos}"\n'
                    'XDG_MUSIC_DIR="$HOME/"\nXDG_TEMPLATES_DIR="/srv/templates"\n'
                )
                self.assertClean(render(ROOT, without=True, keep=keep, user_dirs=native))
                home = Path(keep) / 'home'
                prefix = str(home) if DIRECT else '/home/tester'
                self.assertEqual((home / '.config/user-dirs.dirs').read_text(), native)
                self.assertEqual((home / '.config/user-dirs.dirs').stat().st_mode & 0o777, 0o644)
                shell = tomllib.loads((home / '.config/noctalia/90-shell.toml').read_text())
                apps = tomllib.loads((home / '.config/noctalia/95-desktop-apps.toml').read_text())
                self.assertEqual(shell['shell']['screenshot']['directory'], f'{prefix}/{pictures}/Screenshots')
                self.assertEqual(apps['plugin_settings']['rylos/tailnet']['taildrop_dir'], f'{prefix}/{downloads}')
                self.assertEqual(
                    apps['plugin_settings']['noctalia/screen_recorder']['directory'], f'{prefix}/{videos}/Recordings'
                )
                niri = (home / '.config/niri/cfg/misc.kdl').read_text()
                self.assertIn(pictures.replace('%', '%%') + '/Screenshots/', niri)

    def test_partial_folder_overrides_keep_the_other_installer_entries(self):
        native = (
            '# Installer choice\nXDG_PICTURES_DIR="$HOME/Images"\n'
            'XDG_DOCUMENTS_DIR="$HOME/Documents personnels"\n'
            'XDG_DOWNLOAD_DIR="$HOME/Téléchargements"\nXDG_MUSIC_DIR="$HOME/"\n'
        )
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(
                render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep, user_dirs=native)
            )
            home = Path(keep) / 'home'
            expected = native.replace('$HOME/Images', '$HOME/Bilder') + 'XDG_VIDEOS_DIR="$HOME/Filme"\n'
            self.assertEqual((home / '.config/user-dirs.dirs').read_text(), expected)

    def test_niri_screenshot_path_escapes_native_quotes_and_strftime_percent(self):
        native = 'XDG_PICTURES_DIR="$HOME/Photos \\"été\\" & 100%"\n'
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep, user_dirs=native))
            niri = (Path(keep) / 'home/.config/niri/cfg/misc.kdl').read_text()
            self.assertIn('Photos \\"été\\" & 100%%/Screenshots/', niri)

    def test_supplement_settings_reach_the_rendered_files(self):
        with tempfile.TemporaryDirectory() as keep:
            result = render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep)
            self.assertClean(result)
            home = Path(keep) / 'home'
            codex = (home / '.codex/config.toml').read_text()
            self.assertIn('[mcp_servers.notes]', codex)
            self.assertIn('ZOTERO_LOCAL_WRITE = "true"', codex)
            self.assertIn(f'command = "{home if DIRECT else "/home/tester"}/.local/bin/example-notes-mcp"', codex)
            display = (home / '.config/niri/cfg/display.kdl').read_text()
            self.assertIn(
                'output "DP-9" {\n    mode "2560x1440@59.951"\n    scale 1.25\n    position x=0 y=0\n}', display
            )
            self.assertIn('output "HDMI-A-7" {\n}', display)
            keyboard = (home / '.config/niri/cfg/input.kdl').read_text()
            self.assertIn(
                'layout "us,de"\n            variant "intl,"\n            options "grp:alt_shift_toggle"', keyboard
            )
            extras = json.loads((home / '.config/nvim/lazyvim.json').read_text())['extras']
            self.assertEqual(extras[-2:], ['lazyvim.plugins.extras.lang.tailwind', 'lazyvim.plugins.extras.lang.ruby'])
            claude = json.loads((home / '.claude/settings.json').read_text())
            self.assertIs(claude['enabledPlugins']['example-lsp@example-plugins'], True)
            self.assertEqual(claude['extraKnownMarketplaces']['example-plugins']['source']['repo'], 'example/plugins')

    def test_folder_and_wallpaper_settings_reach_noctalia(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep))
            home = Path(keep) / 'home'
            prefix = str(home) if DIRECT else '/home/tester'
            shell = (home / '.config/noctalia/90-shell.toml').read_text()
            self.assertIn(f'directory = "{prefix}/Bilder/Screenshots"', shell)
            self.assertIn(f'directory = "{prefix}/Wallpapers"', shell)
            self.assertIn('path = "/usr/share/backgrounds/example.png"', shell)
            apps = (home / '.config/noctalia/95-desktop-apps.toml').read_text()
            self.assertIn(f'directory = "{prefix}/Filme/Recordings"', apps)

    def test_password_managers_and_credential_prompts_are_blocked_from_capture(self):
        import re

        rules = (ROOT / 'home/dot_config/niri/cfg/rules.kdl').read_text()
        rule = re.search(r'match app-id=r#"([^"]+)"#\s*block-out-from "screen-capture"', rules)
        self.assertIsNotNone(rule)
        pattern = re.compile(rule[1])
        for app_id in (
            'Proton Pass',
            'Bitwarden',
            '1Password',
            'org.keepassxc.KeePassXC',
            'gcr-prompter',
            'pinentry-qt',
            'org.gnupg.pinentry-qt',
            'org.gnome.World.Secrets',
        ):
            self.assertRegex(app_id, pattern)
        for app_id in ('Alacritty', 'zen', 'SilverBullet', 'org.gnome.Nautilus'):
            self.assertNotRegex(app_id, pattern)

    def test_proton_pass_desktop_app_is_a_default_application(self):
        import yaml

        group = yaml.safe_load((ROOT / 'defaults/packages/desktop_apps.yml').read_text())
        self.assertIn('proton-pass', group['packages'])
        self.assertNotIn('proton-pass', group.get('required', []), 'a supplement may omit it')

    def test_noctalia_public_defaults_skip_the_wizard_and_lock_when_idle(self):
        import tomllib

        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            shell = tomllib.loads((home / '.config/noctalia/90-shell.toml').read_text())
            keybinds = (home / '.config/niri/cfg/keybinds.kdl').read_text()
        self.assertIs(shell['shell']['setup_wizard_enabled'], False)
        self.assertIs(shell['shell']['polkit_agent'], True)
        behaviors = shell['idle']['behavior']
        self.assertEqual((behaviors['lock']['action'], behaviors['lock']['timeout']), ('lock', 300))
        self.assertEqual(behaviors['screen-off']['action'], 'screen_off')
        self.assertGreater(behaviors['screen-off']['timeout'], behaviors['lock']['timeout'])
        self.assertTrue(all(behavior['enabled'] for behavior in behaviors.values()))
        self.assertNotIn('suspend', behaviors)  # a laptop that suspends by itself loses work
        self.assertIn('Mod+Ctrl+I', keybinds)
        self.assertIn('"caffeine-toggle"', keybinds)

    def test_overrides_are_rendered_last_and_win(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep))
            home = Path(keep) / 'home'
            self.assertIn('Mod+F12', (home / '.config/niri/user.kdl').read_text())
            self.assertTrue((home / '.config/niri/config.kdl').read_text().rstrip().endswith('include "user.kdl"'))
            self.assertIn('top_center', (home / '.config/noctalia/97-supplement.toml').read_text())
            imports = __import__('tomllib').loads((home / '.config/alacritty/alacritty.toml').read_text())['general'][
                'import'
            ]
            self.assertEqual(
                imports,
                [
                    '~/.config/alacritty/themes/noctalia.toml',
                    '~/.config/alacritty/shaffy.toml',
                    '~/.config/alacritty/profiles.toml',
                    '~/.config/alacritty/supplement.toml',
                ],
            )
            self.assertIn('size = 11.0', (home / '.config/alacritty/supplement.toml').read_text())
            # fish reads conf.d first and config.fish last; the supplement must win over both.
            greeting = subprocess.run(
                ['fish', '-c', 'fish_greeting'],
                capture_output=True,
                text=True,
                timeout=30,
                env={
                    'HOME': str(home),
                    'XDG_CONFIG_HOME': str(home / '.config'),
                    'PATH': '/usr/bin:/bin',
                    'LANG': 'C.UTF-8',
                },
                check=False,
            )
            self.assertIn('synthetic-supplement-greeting', greeting.stdout)

    def test_without_overrides_the_override_files_exist_and_are_empty(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            for target in (
                '.config/niri/user.kdl',
                '.config/noctalia/97-supplement.toml',
                '.config/fish/supplement.fish',
                '.config/alacritty/supplement.toml',
            ):
                self.assertEqual((home / target).read_text(), '', target)
            # The public wallpaper is the one the noctalia package installs; none is redistributed.
            shell = (home / '.config/noctalia/90-shell.toml').read_text()
            self.assertEqual(shell.count('"/usr/share/noctalia/assets/noctalia-wallpaper.png"'), 3)
            self.assertFalse((home / '.local/share/wallpapers').exists())

    def test_without_profiles_the_index_files_are_empty(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            for target in (
                '.config/niri/profiles.kdl',
                '.config/fish/profiles.fish',
                '.config/alacritty/profiles.toml',
            ):
                self.assertEqual((home / target).read_text(), '', target)
            for place in profiles.places().values():
                self.assertEqual(list(home.glob(place)), [], place)

    def test_profile_fragments_load_in_list_order_before_the_supplements(self):
        """Each tool loads the profiles' fragments in config.yaml's order, then the supplement's.

        Which of two Niri files wins a key: Niri's include documentation (docs/wiki/Configuration:-
        Include.md in github.com/niri-wm/niri, since 25.11) says includes are positional and override
        what was set before them, and that binds override previously-defined conflicting keys. So
        bob's Mod+F11 wins over alice's, and the supplement's Mod+F12 over alice's. niri validate
        accepts a key bound in two included files but cannot show which one wins; this test holds
        the order that gives the documentation's rule this meaning.
        """
        with tempfile.TemporaryDirectory() as directory:
            supplement = with_profiles(directory)
            keep = Path(directory) / 'keep'
            keep.mkdir()
            self.assertClean(render(ROOT, supplement=supplement, keep=keep))
            config = keep / 'home/.config'
            self.assertEqual(
                (config / 'niri/profiles.kdl').read_text(),
                'include "profiles/01-alice-tools.kdl"\ninclude "profiles/02-bob-keys.kdl"\n',
            )
            self.assertIn('Mod+F11 { spawn "false"; }', (config / 'niri/profiles/02-bob-keys.kdl').read_text())
            includes = re.findall(r'^include "(.*)"$', (config / 'niri/config.kdl').read_text(), re.M)
            self.assertEqual(includes[-2:], ['profiles.kdl', 'user.kdl'])
            self.assertEqual(
                (config / 'fish/profiles.fish').read_text(),
                'source $__fish_config_dir/"profiles/01-alice-tools.fish"\n'
                'source $__fish_config_dir/"profiles/02-bob-keys.fish"\n',
            )
            fish = subprocess.run(
                ['fish', '-c', 'fish_greeting; example_profile'],
                capture_output=True,
                text=True,
                timeout=30,
                env={
                    'HOME': str(keep / 'home'),
                    'XDG_CONFIG_HOME': str(config),
                    'PATH': '/usr/bin:/bin',
                    'LANG': 'C.UTF-8',
                },
                check=False,
            )
            self.assertEqual(fish.stdout.split(), ['synthetic-supplement-greeting', 'bob'], fish.stderr)
            imports = tomllib.loads((config / 'alacritty/profiles.toml').read_text())['general']['import']
            self.assertEqual(
                imports,
                ['~/.config/alacritty/profiles/01-alice-tools.toml', '~/.config/alacritty/profiles/02-bob-keys.toml'],
            )
            parent = tomllib.loads((config / 'alacritty/alacritty.toml').read_text())['general']['import']
            self.assertEqual(parent[-2:], ['~/.config/alacritty/profiles.toml', '~/.config/alacritty/supplement.toml'])
            # Noctalia and mise read their folders in name order: the public files, the profiles', the supplement's.
            noctalia = sorted(path.name for path in (config / 'noctalia').glob('9*.toml'))
            self.assertEqual(
                noctalia[noctalia.index('95-desktop-apps.toml') :],
                [
                    '95-desktop-apps.toml',
                    '96-profile-01-alice-tools.toml',
                    '96-profile-02-bob-keys.toml',
                    '97-supplement.toml',
                    '99-runtime.toml',
                ],
            )
            self.assertEqual(
                sorted(path.name for path in (config / 'mise/conf.d').iterdir()),
                ['80-profile-01-alice-tools.toml', '80-profile-02-bob-keys.toml', '90-supplement.toml'],
            )
            self.assertEqual(
                (config / 'mise/conf.d/80-profile-02-bob-keys.toml').read_text(), '[env]\nEXAMPLE_PROFILE = "bob"\n'
            )

    def test_identity_and_folders_render_from_the_settings(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep))
            home = Path(keep) / 'home'
            self.assertEqual(
                (home / '.config/git/config').read_text(),
                '[user]\n    name = Test Person\n    email = test@example.invalid\n'
                '    signingkey = /etc/os-release\n'
                + GIT_DEFAULTS
                + '    gpgsign = true\n[gpg]\n    format = ssh\n'
                + GIT_GITHUB,
            )
            dirs = (home / '.config/user-dirs.dirs').read_text()
            self.assertIn('XDG_PICTURES_DIR="$HOME/Bilder"', dirs)
            self.assertNotIn('XDG_DOCUMENTS_DIR=', dirs)

    def test_assets_are_copied_from_the_supplement(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep))
            home = Path(keep) / 'home'
            self.assertEqual(
                (home / '.local/share/fonts/Example-Regular.otf').read_text(), 'OTTO synthetic font bytes\n'
            )
            launcher = home / '.local/bin/example-launcher'
            self.assertEqual(oct(launcher.stat().st_mode & 0o777), '0o755')
            self.assertEqual(oct((home / '.config/example/token-free.conf').stat().st_mode & 0o777), '0o600')
            self.assertIn('node = "24.0.0"', (home / '.config/mise/conf.d/90-supplement.toml').read_text())
            photo = home / 'Wallpapers/example photo.jpg'
            self.assertFalse(photo.is_symlink())
            self.assertEqual(photo.read_text(), 'synthetic picture bytes\n')

    def test_an_asset_under_an_ignored_target_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            supplement = Path(directory) / 'supplement'
            shutil.copytree(ROOT / 'tests/fixtures/supplements/comprehensive', supplement)
            config = supplement / 'config.yaml'
            config.write_text(
                config.read_text().replace(
                    '  "~/Wallpapers/example photo.jpg"', '  "~/.config/Zettlr/example photo.jpg"'
                )
            )  # zettlr is disabled
            problems = render(ROOT, supplement=supplement)['problems']
            self.assertIn('assets.~/.config/Zettlr/example photo.jpg: its target is ignored here', '\n'.join(problems))

    def test_account_endpoints_render_only_when_set(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep))
            home = Path(keep) / 'home'
            self.assertIn(
                'admin_url = "https://headscale.example.invalid"',
                (home / '.config/noctalia/95-desktop-apps.toml').read_text(),
            )
            self.assertIn(
                f'screenshot-path "{home if DIRECT else "/home/tester"}/Bilder/Screenshots/',
                (home / '.config/niri/cfg/misc.kdl').read_text(),
            )
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            self.assertNotIn('admin_url', (home / '.config/noctalia/95-desktop-apps.toml').read_text())
            launcher = (home / '.local/share/applications/silverbullet.desktop').read_text()
            appimage = f'{home if DIRECT else "/home/tester"}/.local/lib/silverbullet-desktop/SilverBullet.AppImage'
            self.assertIn(f'Exec="{appimage}" %U', launcher)
            self.assertIn(f'TryExec={appimage}', launcher)
            self.assertNotIn('--no-sandbox', launcher)
            self.assertNotIn('text/markdown', launcher)  # Markdown files keep their own application
            beeper = (home / '.local/share/applications/Beeper.desktop').read_text()
            appimage = f'{home if DIRECT else "/home/tester"}/.local/lib/beeper/Beeper.AppImage'
            self.assertIn(f'Exec="{appimage}" %U', beeper)
            self.assertIn(f'TryExec={appimage}', beeper)
            self.assertNotIn('--no-sandbox', beeper)
            self.assertIn(
                f'screenshot-path "{home if DIRECT else "/home/tester"}/Screenshots/',
                (home / '.config/niri/cfg/misc.kdl').read_text(),
            )
            # Export profiles, citation styles and Pandoc filters are a supplement's house style.
            self.assertFalse((home / '.local/share/pandoc').exists())
            # Docker belongs to the default desktop, so its rootless engine needs no supplement.
            self.assertEqual(
                os.readlink(home / '.config/systemd/user/default.target.wants/docker.service'),
                '/usr/lib/systemd/user/docker.service',
            )
            self.assertIn(
                'DOCKER_HOST=unix://${XDG_RUNTIME_DIR}/docker.sock',
                (home / '.config/environment.d/40-docker.conf').read_text(),
            )
            self.assertIn('DOCKER_HOST', (home / '.config/fish/conf.d/25-docker.fish').read_text())
            self.assertEqual(json.loads((home / '.config/docker/daemon.json').read_text())['ip'], '127.0.0.1')

    def test_integrations_render_only_while_managed(self):
        wants = '.config/systemd/user/default.target.wants/syncthing.service'
        ssh_autostart = '.config/autostart/shaffy-proton-pass.desktop'
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, supplement=ROOT / 'tests/fixtures/supplements/comprehensive', keep=keep))
            home = Path(keep) / 'home'
            self.assertEqual(os.readlink(home / wants), '/usr/lib/systemd/user/syncthing.service')
            self.assertIn(
                f'TryExec=/usr/bin/proton-pass\nExec="{home if DIRECT else "/home/tester"}/.local/bin/shaffy-desktop"'
                ' start-in-tray proton-pass /usr/bin/proton-pass\n',
                (home / ssh_autostart).read_text(),
            )
            self.assertTrue((home / '.config/autostart/Nextcloud.desktop').is_file())
            self.assertTrue((home / '.ssh/config').is_file())
            # The agent environment follows the managed desktop integration.
            self.assertEqual(
                (home / '.config/environment.d/90-proton-pass-ssh-agent.conf').read_text(),
                'SSH_AUTH_SOCK=${HOME}/.ssh/proton-pass-ssh-agent.sock\n',
            )
            self.assertIn('SSH_AUTH_SOCK', (home / '.config/fish/conf.d/30-ssh-agent.fish').read_text())
            fish = home / '.config/fish/conf.d/30-ssh-agent.fish'
            for forwarded in (None, '/synthetic/forwarded-agent.sock'):
                env = {**os.environ, 'HOME': str(home)}
                env.pop('SSH_AUTH_SOCK', None)
                if forwarded:
                    env['SSH_AUTH_SOCK'] = forwarded
                result = subprocess.run(
                    ['fish', '--no-config', '-c', 'source "$argv[1]"; printf %s "$SSH_AUTH_SOCK"', str(fish)],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, forwarded or str(home / '.ssh/proton-pass-ssh-agent.sock'))
            rendered_home = str(home) if DIRECT else '/home/tester'
            self.assertIn(
                f'SSH_AUTH_SOCK {json.dumps(rendered_home + "/.ssh/proton-pass-ssh-agent.sock")}',
                (home / '.config/niri/cfg/misc.kdl').read_text(),
            )
            self.assertIn('Path=shaffy.default\n', (home / '.zotero/zotero/profiles.ini').read_text())
            prefs = (home / '.zotero/zotero/shaffy.default/user.js').read_text()
            self.assertIn(
                f'"extensions.zotero.dataDir", "{home if DIRECT else "/home/tester"}/.local/share/zotero-data"', prefs
            )
            # The data directory user.js names exists before Zotero first starts.
            self.assertTrue((home / '.local/share/zotero-data').is_dir())
            # The folder Better BibTeX's export goes to, which Zettlr cites from.
            self.assertTrue((home / '.local/share/zotero-library').is_dir())
            # Antigravity gets the servers Claude Code and Codex get, in a private file.
            antigravity = home / '.gemini/config/mcp_config.json'
            self.assertEqual(
                sorted(json.loads(antigravity.read_text())['mcpServers']),
                sorted(json.loads((home / '.claude.json').read_text())['mcpServers']),
            )
            self.assertEqual(
                sorted(json.loads(antigravity.read_text())['mcpServers']),
                sorted(tomllib.loads((home / '.codex/config.toml').read_text())['mcp_servers']),
            )
            self.assertEqual(
                [oct(path.stat().st_mode & 0o777) for path in (antigravity.parent.parent, antigravity)],
                ['0o700', '0o600'],
            )
            # A fresh home has no REAPER or Zettlr configuration for their modifiers to change,
            # and the fixture disables zettlr, so none of its files render.
            self.assertFalse((home / '.config/REAPER/reaper.ini').exists())
            self.assertFalse((home / '.config/Zettlr/defaults').exists())
            # Backup settings configure the client; its timers wait for the integration.
            backup = json.loads((home / '.config/restic-home/backup.json').read_text())
            self.assertEqual(
                backup,
                {
                    'home': str(home) if DIRECT else '/home/tester',
                    'host': 'synthetic-laptop',
                    'tags': ['automatic', 'shaffy'],
                    'repository': 'sftp:restic-home-nas:repository',
                    'repository_id': '0123456789abcdef' * 4,
                    'retention': {'daily': 7, 'weekly': 8, 'monthly': 12},
                },
            )
            self.assertIn(
                '    HostName backup.example.invalid\n    Port 2222\n    User restic-test\n',
                (home / '.config/restic-home/ssh_config').read_text(),
            )
            self.assertTrue(
                (home / '.config/restic-home/known_hosts')
                .read_text()
                .startswith('[backup.example.invalid]:2222 ssh-ed25519 AAAA')
            )
            self.assertTrue(
                (home / '.config/restic-home/excludes')
                .read_text()
                .endswith('# From the settings.\n$HOME/Projects/scratch data\n')
            )
            # restic cannot read Docker's sub-UID files, and restic-home fails on what it cannot read.
            self.assertIn('$HOME/.local/share/docker\n', (home / '.config/restic-home/excludes').read_text())
            timer = (home / '.config/systemd/user/restic-home-backup.timer').read_text()
            self.assertTrue(timer.startswith('[Unit]\n'))
            self.assertIn('\nOnCalendar=*-*-* 12:34:00\n', timer)
            self.assertIn('\nPersistent=true\n', timer)  # a laptop that was off at that time catches up
            self.assertFalse(
                os.path.lexists(home / '.config/systemd/user/timers.target.wants/restic-home-backup.timer')
            )
            # The services may write only there, so it must exist before a timer first runs them.
            receipts = home / '.local/state/shaffy/home-backup'
            self.assertEqual(
                (receipts.is_dir(), receipts.stat().st_mode & 0o777, list(receipts.iterdir())), (True, 0o700, [])
            )
            self.assertIn(
                ' %h/.local/state/shaffy/home-backup',
                (home / '.config/systemd/user/restic-home-backup.service').read_text(),
            )
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            for target in (
                wants,
                ssh_autostart,
                '.config/autostart/Nextcloud.desktop',
                '.ssh/config',
                '.config/Zettlr',
                '.zotero',
                '.local/share/zotero-data',
                '.local/share/zotero-library',
                '.config/restic-home',
                '.local/bin/restic-home',
                '.local/state/shaffy/home-backup',
                '.config/systemd/user/restic-home-backup.service',
                '.config/environment.d/90-proton-pass-ssh-agent.conf',
                '.config/fish/conf.d/30-ssh-agent.fish',
                '.gemini',
            ):
                self.assertFalse(os.path.lexists(home / target), target)
            self.assertNotIn('SSH_AUTH_SOCK', (home / '.config/niri/cfg/misc.kdl').read_text())

    def test_the_daily_backup_starts_at_a_quarter_past_one_unless_the_supplement_says_otherwise(self):
        with tempfile.TemporaryDirectory() as temporary:
            supplement = Path(temporary) / 'supplement'
            shutil.copytree(ROOT / 'tests/fixtures/supplements/comprehensive', supplement)
            config = supplement / 'config.yaml'
            config.write_text(config.read_text().replace('  time: "12:34"\n', ''))
            keep = Path(temporary) / 'render'
            keep.mkdir()
            self.assertClean(render(ROOT, supplement=supplement, keep=keep))
            timer = (keep / 'home/.config/systemd/user/restic-home-backup.timer').read_text()
            self.assertIn('\nOnCalendar=*-*-* 01:15:00\n', timer)

    def test_disabled_and_released_ssh_render_no_agent_environment_or_activation(self):
        for state in ('disabled', 'released'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as temporary:
                supplement = Path(temporary) / 'supplement'
                shutil.copytree(ROOT / 'tests/fixtures/supplements/comprehensive', supplement)
                config = supplement / 'config.yaml'
                config.write_text(config.read_text().replace('ssh: managed', f'ssh: {state}'))
                keep = Path(temporary) / 'render'
                keep.mkdir()
                self.assertClean(render(ROOT, supplement=supplement, keep=keep))
                home = keep / 'home'
                for target in (
                    '.config/autostart/shaffy-proton-pass.desktop',
                    '.config/environment.d/90-proton-pass-ssh-agent.conf',
                    '.config/fish/conf.d/30-ssh-agent.fish',
                    '.ssh/config',
                ):
                    self.assertFalse(os.path.lexists(home / target), target)
                self.assertNotIn('SSH_AUTH_SOCK', (home / '.config/niri/cfg/misc.kdl').read_text())

    def test_defaults_leave_outputs_and_keyboard_to_niri_and_localectl(self):
        with tempfile.TemporaryDirectory() as keep:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            self.assertNotIn('output "', (home / '.config/niri/cfg/display.kdl').read_text())
            self.assertNotIn('layout "', (home / '.config/niri/cfg/input.kdl').read_text())
            keybinds = (home / '.config/niri/cfg/keybinds.kdl').read_text()
            self.assertNotRegex(keybinds, r'(?<![\w.-])/home/(?!tester(?:/|"))')  # no other account's home
            self.assertIn(f'"{home if DIRECT else "/home/tester"}/.local/bin/shaffy-desktop"', keybinds)
            for fragment in ('90-shell.toml', '94-desktop-controls.toml', '95-desktop-apps.toml'):
                self.assertNotRegex(
                    (home / '.config/noctalia' / fragment).read_text(), r'(?<![\w.-])/home/(?!tester(?:/|"))'
                )
            self.assertIn(
                f'directory = "{home if DIRECT else "/home/tester"}/Screenshots"',
                (home / '.config/noctalia/90-shell.toml').read_text(),
            )
            self.assertEqual((home / '.config/git/config').read_text(), GIT_DEFAULTS + GIT_GITHUB)
            self.assertFalse((home / '.config/user-dirs.dirs').exists())

    def test_plugins_come_from_noctalia_sources_not_this_repository(self):
        """Noctalia resolves the rendered fragments to its official and community sources, enabled
        and updating every plugin."""
        import tomllib

        with tempfile.TemporaryDirectory() as keep, tempfile.TemporaryDirectory() as scratch:
            self.assertClean(render(ROOT, without=True, keep=keep))
            home = Path(keep) / 'home'
            env = {'PATH': os.environ['PATH'], 'HOME': scratch, 'XDG_CONFIG_HOME': str(home / '.config')}
            for kind in ('STATE', 'DATA', 'CACHE'):
                env[f'XDG_{kind}_HOME'] = scratch
            exported = subprocess.run(
                ['noctalia', 'config', 'export', 'full'], env=env, capture_output=True, text=True, check=True
            )
            plugins = tomllib.loads(exported.stdout)['plugins']
            self.assertEqual(plugins['auto_update'], 'all')
            self.assertEqual(
                {s['name']: s['enabled'] for s in plugins['source']}, {'official': True, 'community': True}
            )
            self.assertEqual(len(plugins['enabled']), 7)
            self.assertFalse((home / '.local/share/noctalia/plugins').exists())

    def test_broken_configuration_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / 'checkout'
            for part in ('home', '.agents', 'lib', 'schema', 'defaults'):
                shutil.copytree(ROOT / part, checkout / part, ignore=shutil.ignore_patterns('__pycache__'))
            (checkout / 'scripts').mkdir()
            for script in ('merge-ai-config.py', 'validate-tmux-config.py'):
                shutil.copy(ROOT / 'scripts' / script, checkout / 'scripts')
            with (checkout / 'home/dot_config/niri/cfg/keybinds.kdl.tmpl').open('a') as stream:
                stream.write('\nbinds { Mod+Q { spawn "x" } \n')
            with (checkout / 'home/dot_config/fish/conf.d/40-mise.fish').open('a') as stream:
                stream.write('\nif true\n')
            problems = render(checkout, without=True)['problems']
            self.assertTrue(any(p.startswith('niri: ') for p in problems), problems)
            self.assertTrue(any(p.startswith('fish: .config/fish/conf.d/40-mise.fish') for p in problems), problems)


@host_test('chezmoi renders the removal template', tools=('chezmoi',))
class RemovalTemplateTests(unittest.TestCase):
    """home/dot_config/.chezmoiremove.tmpl over a home that holds fragments of profiles that left."""

    def test_every_removal_pattern_is_relative_to_the_config_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            supplement = root / 'supplement'
            supplement.mkdir()
            (supplement / 'config.yaml').write_text('schema_version: 1\nsupplement_id: t\nprofiles: [alice/notes]\n')
            vendor_profile(
                supplement,
                'alice/notes',
                {
                    'profile.yaml': 'schema_version: 1\ndescription: x\n'
                    'overrides:\n  fish: a.fish\n  noctalia: a.toml\n',
                    'a.fish': '# alice\n',
                    'a.toml': '[osd]\nposition = "top_center"\n',
                },
            )
            home = root / 'home'
            state = home / '.local/state/shaffy'
            state.mkdir(parents=True)
            (state / 'binding.json').write_text(
                json.dumps({'binding': {'mode': 'supplement', 'path': str(supplement)}})
            )
            stale = [
                '.config/niri/profiles/01-gone-old.kdl',
                '.config/fish/profiles/02-gone-old.fish',
                '.config/alacritty/profiles/05-gone-old.toml',
                '.config/noctalia/96-profile-02-gone-old.toml',
                '.config/mise/conf.d/80-profile-01-gone-old.toml',
            ]
            # A pattern chezmoi would match against other files, or refuse, which stops the whole apply.
            unsafe = [
                '.config/fish/profiles/*.fish',
                '.config/niri/profiles/[x.kdl',
                '.config/noctalia/96-profile-{x}.toml',
                '.config/mise/conf.d/80-profile-a\\b.toml',
                '.config/alacritty/profiles/a\nb.toml',
            ]
            kept = [
                '.config/fish/profiles/01-alice-notes.fish',  # alice/notes is still listed
                '.config/noctalia/96-profile-01-alice-notes.toml',
                '.config/noctalia/97-supplement.toml',
                '.config/mise/conf.d/90-supplement.toml',
                '.config/mise/conf.d/50-mine.toml',
            ]
            for target in stale + unsafe + kept:
                (home / target).parent.mkdir(parents=True, exist_ok=True)
                (home / target).write_text('# planted\n')
            (root / 'chezmoi.toml').write_text(f'persistentState = "{root / "state.boltdb"}"\n')
            result = subprocess.run(
                [
                    'chezmoi',
                    '--config',
                    str(root / 'chezmoi.toml'),
                    '--source',
                    str(ROOT / 'home'),
                    '--destination',
                    str(home),
                    'execute-template',
                    '--file',
                    str(ROOT / 'home/dot_config/.chezmoiremove.tmpl'),
                ],
                capture_output=True,
                text=True,
                env={'HOME': str(home), 'PATH': '/usr/bin:/bin', 'XDG_RUNTIME_DIR': directory, 'LANG': 'C.UTF-8'},
                timeout=60,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(sorted(lines), sorted(target.removeprefix('.config/') for target in stale))
        places = [pattern.removeprefix('.config/') for pattern in profiles.places().values()]
        for line in lines:
            with self.subTest(line=line):
                self.assertFalse(line.startswith(('/', '.config/')))  # chezmoi aborts the apply on an absolute one
                self.assertTrue(any(fnmatch.fnmatchcase(line, place) for place in places))


@host_test('systemd-hwdb compiles the keyboard map', tools=('systemd-hwdb',))
class KeyboardMapRenderTests(unittest.TestCase):
    def test_a_profile_keyboard_map_reaches_the_system_settings(self):
        """The text the keyboard role installs as one file compiles, and udev reads the supplement's part
        last: its key wins where both map one, and the profile's other keys apply."""
        from shaffy.loader import load

        match = 'evdev:input:b0003v1234p5678*'
        with tempfile.TemporaryDirectory() as directory:
            supplement = Path(directory) / 'supplement'
            supplement.mkdir()
            (supplement / 'own.hwdb').write_text(f'{match}\n KEYBOARD_KEY_70039=capslock\n')
            (supplement / 'config.yaml').write_text(
                'schema_version: 1\nsupplement_id: t\nprofiles: [alice/keys]\noverrides:\n  keyboard_hwdb: own.hwdb\n'
            )
            vendor_profile(
                supplement,
                'alice/keys',
                {
                    'profile.yaml': 'schema_version: 1\ndescription: x\noverrides:\n  keyboard_hwdb: keys.hwdb\n',
                    'keys.hwdb': f'{match}\n KEYBOARD_KEY_70039=leftmeta\n KEYBOARD_KEY_700e2=leftctrl\n',
                },
            )
            text = load(ROOT, supplement=supplement)['shaffy']['system_overrides']['keyboard_hwdb']
            root = Path(directory) / 'root'
            (root / 'etc/udev/hwdb.d').mkdir(parents=True)
            (root / 'etc/udev/hwdb.d/90-shaffy-keyboard.hwdb').write_text(text)  # as roles/keyboard writes it
            compiled = subprocess.run(
                ['systemd-hwdb', 'update', '--root', str(root)], capture_output=True, text=True, check=False
            )
            self.assertEqual(compiled.returncode, 0, compiled.stderr)
            query = subprocess.run(
                ['systemd-hwdb', 'query', '--root', str(root), 'evdev:input:b0003v1234p5678e0111-e0,1,4,11,14,k71'],
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(sorted(query.stdout.split()), ['KEYBOARD_KEY_70039=capslock', 'KEYBOARD_KEY_700e2=leftctrl'])


@unittest.skipIf(REASON, f'render sandbox unavailable: {REASON}')
class DotfilesRenderTests(unittest.TestCase):
    """The supplement's dotfiles, applied after the public home in the same synthetic home."""

    def render(self, change=None, keep=None):
        """Render the comprehensive fixture after CHANGE(dotfiles folder) in a copy of it."""
        with tempfile.TemporaryDirectory() as directory:
            supplement = Path(directory) / 'supplement'
            shutil.copytree(ROOT / 'tests/fixtures/supplements/comprehensive', supplement)
            if change:
                change(supplement / 'dotfiles')
            return render(ROOT, supplement=supplement, keep=keep)

    def problems(self, change):
        return '\n'.join(self.render(change)['problems'])

    def test_the_dotfiles_render_after_the_home_validate_and_converge(self):
        with tempfile.TemporaryDirectory() as keep:
            result = self.render(keep=keep)
            self.assertEqual(result['problems'], [])
            self.assertTrue(result['converged'])
            home = Path(keep) / 'home'
            identity = (home / '.config/example-dotfiles/identity.toml').read_text()
            self.assertIn('email = "test@example.invalid"', identity)  # .shaffy.settings
            self.assertIn('greeting = "hello from the dotfiles"', identity)  # .chezmoidata and a template
            self.assertIn('shaffy_environment = ""', identity)  # no SHAFFY_ variable reaches the dotfiles
            self.assertIn('// JSONC', (home / '.config/example-dotfiles/settings.json').read_text())
            self.assertTrue((home / '.config/fish/conf.d/50-example.fish').is_file())
            self.assertTrue((home / '.local/share/example-dotfiles').is_dir())
            self.assertEqual((home / '.config/example-exact/kept.conf').read_text(), 'kept = true\n')
            self.assertEqual((home / '.config/example-app/state.ini').read_text(), 'managed = true\n')
            self.assertEqual(os.readlink(home / '.example-link'), '.config/example-dotfiles/settings.json')
            self.assertFalse((home / 'README.md').exists())  # the dotfiles' own .chezmoiignore

    def test_a_broken_fish_drop_in_fails_as_fish_reads_the_whole_home(self):
        problems = self.problems(lambda tree: (tree / 'dot_config/fish/conf.d/50-example.fish').write_text('if\n'))
        self.assertIn('fish: .config/fish/conf.d/50-example.fish', problems)

    def test_a_broken_desktop_entry_fails_though_the_file_is_the_dotfiles(self):
        def broken(tree):
            (tree / 'dot_config/example-dotfiles/broken.desktop').write_text('[Desktop Entry]\nName=Broken\n')

        self.assertIn('desktop entry: .config/example-dotfiles/broken.desktop', self.problems(broken))

    def test_a_broken_alacritty_import_fails_though_the_file_is_the_dotfiles(self):
        def broken(tree):
            (tree / 'dot_config/alacritty').mkdir()
            (tree / 'dot_config/alacritty/mine.toml').write_text('= x\n')

        self.assertIn('.config/alacritty/mine.toml: TOMLDecodeError', self.problems(broken))

    def test_passes_that_fight_over_a_folder_never_converge(self):
        # The preflight refuses this overlap first; the render's second round is the backstop.
        result = self.render(lambda tree: (tree / 'private_dot_local').rename(tree / 'dot_local'))
        self.assertFalse(result['converged'])
        self.assertIn('a second apply still changed files', '\n'.join(result['problems']))

    def test_a_modify_template_that_never_settles_fails(self):
        def growing(tree):
            (tree / 'dot_config/example-app/modify_state.ini').write_text(
                '{{- /* chezmoi:modify-template */ -}}\n{{ .chezmoi.stdin }}more\n'
            )

        result = self.render(growing)
        self.assertFalse(result['converged'])
        self.assertIn('dotfiles: a second apply still changed files', '\n'.join(result['problems']))

    def test_a_link_into_the_captured_source_is_reported(self):
        def into_source(tree):
            (tree / 'symlink_dot_source-link.tmpl').write_text('{{ .chezmoi.sourceDir }}/README.md\n')

        self.assertIn('~/.source-link links into the captured source', self.problems(into_source))

    def test_a_script_is_reported_and_the_dotfiles_are_not_applied(self):
        with tempfile.TemporaryDirectory() as keep:
            result = self.render(lambda tree: (tree / 'run_once_example.sh').write_text('#!/bin/sh\n'), keep=keep)
            self.assertIn('dotfiles: run_once_example.sh is a script', '\n'.join(result['problems']))
            self.assertFalse((Path(keep) / 'home/.config/example-dotfiles').exists())
            self.assertTrue((Path(keep) / 'home/.config/fish/config.fish').is_file())

    def test_a_chezmoiroot_names_the_source_inside_the_dotfiles(self):
        def rooted(tree, named):
            inner = tree / 'home'
            inner.mkdir()
            for path in list(tree.iterdir()):
                if path != inner:
                    path.rename(inner / path.name)
            (tree / '.chezmoiroot').write_text(named + '\n')
            (tree / 'install').mkdir()
            # Outside the root, so never read; it would leave its mark in the home if it ran.
            (tree / 'install/run_setup.sh').write_text('#!/bin/sh\ntouch "$HOME/script-ran"\n')

        with tempfile.TemporaryDirectory() as keep:
            result = self.render(lambda tree: rooted(tree, 'home'), keep=keep)
            self.assertEqual(result['problems'], [])
            self.assertTrue((Path(keep) / 'home/.config/example-dotfiles/identity.toml').is_file())
        self.assertIn(
            ".chezmoiroot names '../overrides', outside the dotfiles",
            self.problems(lambda tree: rooted(tree, '../overrides')),
        )

    def test_a_chezmoiroot_below_the_top_is_refused_and_nothing_outside_the_root_runs(self):
        def twice_rooted(tree):
            (tree / 'home').mkdir()
            (tree / '.chezmoiroot').write_text('home\n')
            (tree / 'home/.chezmoiroot').write_text('..\n')
            (tree / 'install').mkdir()
            (tree / 'install/run_setup.sh').write_text('#!/bin/sh\ntouch "$HOME/script-ran"\n')

        with tempfile.TemporaryDirectory() as keep:
            problems = '\n'.join(self.render(twice_rooted, keep=keep)['problems'])
            self.assertIn('dotfiles: home/.chezmoiroot is a .chezmoiroot below the top of the dotfiles', problems)
            self.assertFalse((Path(keep) / 'home/script-ran').exists())

    def test_a_file_that_names_the_captured_source_is_refused(self):
        def naming(tree):
            (tree / 'dot_config/example-dotfiles/source.txt.tmpl').write_text('{{ .chezmoi.sourceDir }}\n')

        self.assertIn(
            '~/.config/example-dotfiles/source.txt holds the path of the captured source', self.problems(naming)
        )


@unittest.skipIf(REASON or DIRECT, f'bubblewrap sandbox unavailable: {REASON or "direct mode"}')
class SandboxIsolationTests(unittest.TestCase):
    def test_the_sandbox_cannot_write_the_host_or_see_its_processes(self):
        marker = f'shaffy-probe-{os.getpid()}'
        probe = (
            'for d in /var/tmp /dev/shm /etc /usr "$HOME"; do '
            f'touch "$d/{marker}" 2>/dev/null && echo "wrote $d"; done; '
            'echo "processes $(ls /proc | grep -c "^[0-9]")"; id -u; hostname'
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sandbox._prepare(root, None)
            result = subprocess.run(
                sandbox._bwrap(root, ROOT, None, ['/bin/sh', '-c', probe]),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = result.stdout.splitlines()
            # Only the synthetic home and the render's own temporary files are writable.
            self.assertEqual(
                [line for line in lines if line.startswith('wrote')],
                ['wrote /var/tmp', 'wrote /dev/shm', 'wrote /home/tester'],
            )
            self.assertTrue((root / 'home' / marker).exists())
        for host in ('/var/tmp', '/dev/shm'):
            self.assertFalse(os.path.lexists(Path(host) / marker), f'the sandbox wrote the host {host}')
        processes = int(next(line for line in lines if line.startswith('processes')).split()[1])
        self.assertLess(processes, 10, 'the sandbox sees host processes')  # its own pipeline only
        self.assertEqual(lines[-2:], ['4242', 'synthetic-host'])


class DirectModeTests(unittest.TestCase):
    def test_direct_mode_is_refused_outside_a_container(self):
        with (
            mock.patch.dict(os.environ, {'SHAFFY_RENDER_DIRECT': '1'}),
            mock.patch.object(sandbox, '_container', return_value=False),
            self.assertRaisesRegex(RenderError, 'only inside a disposable container'),
        ):
            render(ROOT, without=True)

    def test_direct_mode_is_refused_for_a_real_apply(self):
        with (
            mock.patch.dict(os.environ, {'SHAFFY_RENDER_DIRECT': '1'}),
            mock.patch.object(sandbox, '_container', return_value=True),
            self.assertRaisesRegex(RenderError, 'preflight of a real apply'),
        ):
            render(ROOT, without=True, allow_direct=False)

    def test_direct_mode_is_refused_where_the_account_home_is_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            binding = Path(directory) / '.local/state/shaffy/binding.json'
            binding.parent.mkdir(parents=True)
            binding.write_text('{}')
            entry = mock.Mock(pw_dir=directory)
            with (
                mock.patch.dict(os.environ, {'SHAFFY_RENDER_DIRECT': '1'}),
                mock.patch.object(sandbox, '_container', return_value=True),
                mock.patch.object(sandbox.pwd, 'getpwuid', return_value=entry),
                self.assertRaisesRegex(RenderError, 'shares a real home'),
            ):
                render(ROOT, without=True)


@unittest.skipIf(REASON, f'render sandbox unavailable: {REASON}')
class RenderFailureTests(unittest.TestCase):
    def test_a_render_that_times_out_is_a_render_error(self):
        timeout = subprocess.TimeoutExpired(['bwrap'], 1)
        # The release lookup runs Git through the same subprocess.run; only the render times out.
        with (
            mock.patch.object(sandbox, 'release', return_value=None),
            mock.patch.object(sandbox.subprocess, 'run', side_effect=timeout),
            self.assertRaisesRegex(RenderError, 'did not finish within 1 seconds'),
        ):
            render(ROOT, without=True, timeout=1)


if __name__ == '__main__':
    unittest.main()
