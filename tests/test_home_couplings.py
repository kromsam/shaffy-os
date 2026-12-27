"""Deployed home files must not depend on one checkout's absolute path."""

import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import ROOT as REPO

HOME = REPO / 'home'
DESKTOP = 'dot_config/private_Claude/modify_private_claude_desktop_config.json'
DESKTOP_TARGET = '.config/Claude/claude_desktop_config.json'
merge = runpy.run_path(str(REPO / 'scripts/merge-ai-config.py'))


class ClaudeMergeTests(unittest.TestCase):
    def test_a_current_desktop_file_is_returned_byte_for_byte(self):
        # Claude Desktop formats its own file; a merge with nothing to change must not reformat it.
        text = (
            '{\n    "mcpServers": {\n        "zotero": {\n'
            '            "command": "z",\n            "args": []\n        }\n    }\n}'
        )
        self.assertEqual(
            merge['merge_mcp_json'](text, {'zotero': {'command': 'z', 'args': []}}, 'claude-desktop'), text
        )

    def test_an_address_reaches_claude_code_codex_and_antigravity_but_not_claude_desktop(self):
        servers = {'chat': {'url': 'http://127.0.0.1:9000/mcp'}}
        code = json.loads(merge['merge_mcp_json']('{}', servers))
        self.assertEqual(code['mcpServers']['chat'], {'type': 'http', 'url': 'http://127.0.0.1:9000/mcp'})
        codex = tomllib.loads(merge['merge_codex']('model = "x"\n', servers))
        self.assertEqual(codex['mcp_servers']['chat'], {'url': 'http://127.0.0.1:9000/mcp'})
        antigravity = json.loads(merge['merge_mcp_json']('', servers, 'antigravity'))
        self.assertEqual(antigravity['mcpServers']['chat'], {'url': 'http://127.0.0.1:9000/mcp'})
        desktop = '{"mcpServers": {"chat": {"command": "the user\'s own"}}}'
        self.assertEqual(merge['merge_mcp_json'](desktop, servers, 'claude-desktop'), desktop)

    def test_antigravity_keeps_its_own_servers_and_switches(self):
        own = {'command': 'o', 'disabled': True}
        # What Antigravity or its user put in a provided entry stays; the settings' keys are replaced.
        zotero = {'command': 'old', 'args': ['x'], 'serverUrl': 'http://old', 'disabledTools': ['t'], 'headers': {}}
        existing = {'mcpServers': {'own': own, 'zotero': zotero, 'beeper': {'url': 'http://b'}}, 'x': 1}
        servers = {'zotero': {'command': 'z', 'args': [], 'env': {'W': 'false'}}, 'beeper': None}
        output = merge['merge_mcp_json'](json.dumps(existing), servers, 'antigravity')
        self.assertEqual(
            json.loads(output),
            {
                'mcpServers': {
                    'own': own,
                    'zotero': {'disabledTools': ['t'], 'headers': {}, **servers['zotero']},
                },
                'x': 1,
            },
        )
        self.assertEqual(merge['merge_mcp_json'](output, servers, 'antigravity'), output)

    def test_a_string_an_application_cut_through_an_emoji_can_be_written_back(self):
        # JavaScript writes the half that is left as an escape, and UTF-8 has no other form for it.
        text = '{"lastPrompt": "h\u00e9 \\ud83d"}'
        output = merge['merge_mcp_json'](text, {'zotero': {'command': 'z', 'args': []}})
        self.assertIn('"lastPrompt": "h\u00e9 \\ud83d"'.encode(), output.encode())
        self.assertEqual(json.loads(output)['lastPrompt'], json.loads(text)['lastPrompt'])


class CodexMergeTests(unittest.TestCase):
    def test_repeated_rewrites_do_not_add_blank_lines(self):
        servers = {
            'zotero': {'command': 'z', 'args': ['serve'], 'env': {'WRITE': 'false'}},
            'gbrain': {'command': 'g', 'args': []},
        }
        text = (
            'model = "x"\n\n[mcp_servers.zotero]\ncommand = "z"\nargs = ["serve"]\n\n'
            '[mcp_servers.zotero.env]\nWRITE = "true"\n\n[mcp_servers.gbrain]\ncommand = "g"\n'
            'args = []\n\n[projects."/p"]\ntrust_level = "trusted"\n'
        )
        outputs = []
        for _ in range(3):
            text = merge['merge_codex'](text, servers)
            outputs.append(text)
            # The application flips the value back, forcing another rewrite.
            text = text.replace('WRITE = "false"', 'WRITE = "true"')
        self.assertEqual(outputs[0], outputs[1])
        self.assertEqual(outputs[1], outputs[2])
        self.assertNotIn('\n\n\n', outputs[0])

    def test_a_comment_above_the_next_table_survives_a_rewrite(self):
        text = (
            '[mcp_servers.zotero]\ncommand = "old"\n\n# Off: this machine is offline.\n\n# Ask first.\n'
            '[tools]\nweb = false\n\n[mcp_servers.gbrain]\ncommand = "old"\n# The last line.\n'
        )
        servers = {name: {'command': 'new', 'args': []} for name in ('zotero', 'gbrain')}
        output = merge['merge_codex'](text, servers)
        kept = '# Off: this machine is offline.\n\n# Ask first.\n[tools]\nweb = false\n\n# The last line.\n\n'
        self.assertEqual(output.partition('[mcp_servers.')[0], kept)
        self.assertEqual(tomllib.loads(output), {'mcp_servers': servers, 'tools': {'web': False}})

    def test_a_value_may_hold_an_emoji(self):
        servers = {'zotero': {'command': 'z', 'args': ['\U0001f4da caf\u00e9'], 'env': {'NAME': '\U0001f4da'}}}
        self.assertEqual(tomllib.loads(merge['merge_codex']('', servers))['mcp_servers'], servers)


class CheckoutPathTests(unittest.TestCase):
    def test_home_sources_never_name_a_checkout(self):
        # The whole path: a checkout at /work must not match ~/.local/share/workmux.
        checkout = re.compile(re.escape(os.fsencode(str(REPO))) + rb'(?![\w.-])')
        offenders = [
            str(path.relative_to(REPO))
            for path in HOME.rglob('*')
            if path.is_file() and '__pycache__' not in path.parts and checkout.search(path.read_bytes())
        ]
        self.assertEqual(offenders, [])


@unittest.skipUnless(shutil.which('chezmoi'), 'chezmoi is not installed')
class ApplyingCheckoutTests(unittest.TestCase):
    """Render the AI configs from a copy of the source with a marker server."""

    def render(self, source_name, target, existing, supplement=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, dest = root / 'checkout', root / 'home'
            (source / 'scripts').mkdir(parents=True)
            shutil.copy(REPO / 'scripts/merge-ai-config.py', source / 'scripts')
            shutil.copytree(REPO / 'lib', source / 'lib', ignore=shutil.ignore_patterns('__pycache__'))
            shutil.copytree(REPO / 'schema', source / 'schema')
            (source / 'defaults').mkdir()
            (source / 'defaults/config.yaml').write_text(
                'schema_version: 1\nai:\n  mcp_servers:\n    marker:\n'
                '      command: "/only/in/this/checkout"\n      args: []\n'
            )
            if supplement:
                (root / 'supplement').mkdir()
                (root / 'supplement/config.yaml').write_text('schema_version: 1\nsupplement_id: test\n' + supplement)
                binding = {'binding': {'mode': 'supplement', 'path': str(root / 'supplement')}}
                (dest / '.local/state/shaffy').mkdir(parents=True)
                (dest / '.local/state/shaffy/binding.json').write_text(json.dumps(binding))
            shim = source / 'home' / source_name
            shim.parent.mkdir(parents=True)
            shutil.copy(HOME / source_name, shim)
            (dest / target).parent.mkdir(parents=True, exist_ok=True)
            (dest / target).write_text(existing)
            config = root / 'chezmoi.toml'
            config.write_text(f'persistentState = "{root / "state.boltdb"}"\n')
            result = subprocess.run(
                [
                    'chezmoi',
                    '--config',
                    str(config),
                    '--source',
                    str(source / 'home'),
                    '--destination',
                    str(dest),
                    'cat',
                    str(dest / target),
                ],
                capture_output=True,
                text=True,
                cwd=root,
                env={'HOME': str(dest), 'PATH': os.environ['PATH']},
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

    def test_codex_config_uses_this_checkouts_merge_and_servers(self):
        output = self.render('private_dot_codex/modify_private_config.toml', '.codex/config.toml', 'model = "x"\n')
        self.assertIn('/only/in/this/checkout', output)
        self.assertIn('model = "x"', output)

    def test_claude_config_uses_this_checkouts_merge_and_servers(self):
        output = self.render('modify_dot_claude.json', '.claude.json', '{"theme": "dark"}')
        data = json.loads(output)
        self.assertEqual(data['mcpServers']['marker']['command'], '/only/in/this/checkout')
        self.assertEqual(data['theme'], 'dark')

    def test_claude_desktop_config_gets_untyped_servers_and_keeps_preferences(self):
        output = self.render(DESKTOP, DESKTOP_TARGET, '{"preferences": {"sidebarMode": "chat"}}')
        data = json.loads(output)
        self.assertEqual(data['mcpServers']['marker'], {'command': '/only/in/this/checkout', 'args': []})
        self.assertEqual(data['preferences'], {'sidebarMode': 'chat'})

    def test_supplement_can_disable_a_default_and_add_a_server_in_every_client(self):
        supplement = (
            'ai:\n  mcp_servers:\n    marker:\n      enabled: false\n'
            '    new:\n      enabled: true\n      command: "~/bin/new-mcp"\n'
        )
        for source, target, existing, parse, key in (
            (
                'private_dot_codex/modify_private_config.toml',
                '.codex/config.toml',
                'model="kept"\n[mcp_servers.marker]\ncommand="old"\n',
                tomllib.loads,
                'mcp_servers',
            ),
            (
                'modify_dot_claude.json',
                '.claude.json',
                '{"theme":"dark","mcpServers":{"marker":{"command":"old"}}}',
                json.loads,
                'mcpServers',
            ),
            (
                DESKTOP,
                DESKTOP_TARGET,
                '{"preferences":{},"mcpServers":{"marker":{"command":"old"}}}',
                json.loads,
                'mcpServers',
            ),
        ):
            with self.subTest(target=target):
                output = self.render(source, target, existing, supplement)
                servers = parse(output)[key]
                self.assertNotIn('marker', servers)
                self.assertEqual(Path(servers['new']['command']).parts[-3:], ('home', 'bin', 'new-mcp'))
                self.assertNotIn('enabled', servers['new'])
                self.assertEqual(servers['new']['args'], [])

    def test_a_new_claude_file_with_the_default_server_disabled_is_valid_json(self):
        output = self.render(
            'modify_dot_claude.json', '.claude.json', '', 'ai:\n  mcp_servers:\n    marker:\n      enabled: false\n'
        )
        self.assertEqual(json.loads(output), {})


if __name__ == '__main__':
    unittest.main()
