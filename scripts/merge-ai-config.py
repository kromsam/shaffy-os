#!/usr/bin/python3
"""Merge owned MCP, plugin and hook entries, preserving unrelated agent configuration."""

import copy
import json
import os
from pathlib import Path
import re
import sys
import tomllib

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'lib'))
PSTACK_REPOSITORY = 'michael-denyer/pstack-claude'
PSTACK_MARKETPLACE = 'pstack-claude'
PSTACK_PLUGIN = f'pstack@{PSTACK_MARKETPLACE}'
# What marks the hooks this script owns, whichever checkout they name.
SUPPLEMENT_HOOK = 'lint --hook --supplement'


def merge_tables(text, namespace, entries):
    original = tomllib.loads(text)
    if all(original.get(namespace, {}).get(name) == spec for name, spec in entries.items()):
        return text
    result = text
    for name, spec in entries.items():
        if original.get(namespace, {}).get(name) == spec:
            continue
        escaped = re.escape(name)
        # Remove only this server's explicit table and nested tables. Preserve all
        # other settings/comments; refuse unfamiliar inline forms rather than
        # rewriting the app's whole configuration.
        pattern = (
            rf'(?m)^[ \t]*\[[ \t]*{namespace}\.(?:{escaped}|"{escaped}"|\'{escaped}\')'
            r'(?:\.[^\]\n]+)?[ \t]*\][^\n]*(?:\n|$)'
        )
        while match := re.search(pattern, result):
            # Stop at the next table header line itself. A pattern starting with
            # \s* would also swallow the blank lines before that header, leaving
            # them behind and adding blank lines on every rewrite.
            end = re.search(r'(?m)^[ \t]*\[', result[match.end() :])
            stop = match.end() + end.start() if end else len(result)
            # The comments right above that header are about what follows, not about this table.
            above = re.search(r'(?m)(?:^[ \t]*(?:#.*)?(?:\n|\Z))*\Z', result[match.end() : stop])[0]
            result = result[: match.start()] + above.lstrip('\n') + result[stop:]
        if name in tomllib.loads(result).get(namespace, {}):
            kind = 'MCP' if namespace == 'mcp_servers' else namespace
            raise ValueError(f'Review the existing inline {kind} entry for {name}')
        if spec is None:
            continue
        result = result.rstrip() + '\n\n' + toml_table(f'{namespace}.{toml_key(name)}', spec)
    expected = copy.deepcopy(original)
    for name, spec in entries.items():
        if spec is None:
            expected.get(namespace, {}).pop(name, None)
        else:
            expected.setdefault(namespace, {})[name] = spec
    parsed = tomllib.loads(result)
    # Removing the last explicit server table can also remove its implicit parent.
    if expected.get(namespace) == {} and namespace not in parsed:
        del expected[namespace]
    assert parsed == expected, 'Unrelated Codex settings changed'
    return result


def toml_key(key):
    return key if re.fullmatch(r'[A-Za-z0-9_-]+', key) else json.dumps(key, ensure_ascii=False)


def toml_table(header, values):
    text = f'[{header}]\n'
    for key, value in values.items():
        if not isinstance(value, dict):
            text += f'{toml_key(key)} = {json.dumps(value, ensure_ascii=False)}\n'
    for key, value in values.items():
        if isinstance(value, dict):
            text += '\n' + toml_table(f'{header}.{toml_key(key)}', value)
    return text


def merge_codex(text, servers, pstack=None):
    text = merge_tables(text, 'mcp_servers', servers)
    if pstack is None:
        return text
    existing = tomllib.loads(text)
    plugin = {**existing.get('plugins', {}).get(PSTACK_PLUGIN, {}), 'enabled': pstack}
    text = merge_tables(text, 'plugins', {PSTACK_PLUGIN: plugin})
    marketplace = {'source_type': 'git', 'source': f'https://github.com/{PSTACK_REPOSITORY}.git', 'ref': 'main'}
    return merge_tables(text, 'marketplaces', {PSTACK_MARKETPLACE: marketplace})


# The keys a server's settings write (mcp_servers()), and serverUrl, Antigravity's old name for url.
SETTINGS_KEYS = {'command', 'args', 'env', 'url', 'serverUrl'}

# How each client with a JSON `mcpServers` file writes a server, from its settings and the entry
# the file holds now; None leaves it out there.
MCP_ENTRY = {
    # Claude Code's entries name their transport.
    'claude-code': lambda spec, current: {'type': 'http' if 'url' in spec else 'stdio', **spec},
    # Claude Desktop's file holds commands only, without a transport; it reaches HTTP servers
    # through its own connectors and extensions.
    'claude-desktop': lambda spec, current: spec if 'command' in spec else None,
    # Antigravity's app and CLI share one file, which takes the settings' keys as Codex does.
    # What Antigravity or its user put beside them stays: disabled, disabledTools, headers.
    'antigravity': lambda spec, current: {
        **{key: value for key, value in current.items() if key not in SETTINGS_KEYS},
        **spec,
    },
}


def json_text(value):
    """The JSON of a client's file. Half an emoji, which JavaScript leaves when it cuts a string there
    and writes as an escape, stays that escape: UTF-8 cannot hold it."""
    text = json.dumps(value, indent=2, ensure_ascii=False) + '\n'
    return re.sub('[\ud800-\udfff]', lambda half: f'\\u{ord(half[0]):04x}', text)


def merge_mcp_json(text, servers, client='claude-code'):
    result = json.loads(text) if text.strip() else {}
    original = copy.deepcopy(result)
    for name, spec in servers.items():
        if spec is None:
            result.get('mcpServers', {}).pop(name, None)
            continue
        current = result.get('mcpServers', {}).get(name)
        entry = MCP_ENTRY[client](spec, current if isinstance(current, dict) else {})
        if entry is not None:
            result.setdefault('mcpServers', {})[name] = entry
    if result == original and text.strip():
        return text
    # A modifier may be rendering a new file. Empty TOML is valid; empty JSON
    # is not, even when every requested server is disabled.
    return json_text(result)


def supplement_hooks(checkout, codex=False):
    """The hooks that format and lint the bound supplement in an agent session there; they say
    nothing in any other directory (lib/shaffy/lint.py)."""
    command = f'"{checkout}/bin/shaffy" {SUPPLEMENT_HOOK}'

    def group(timeout, matcher=None):
        hooks = {'hooks': [{'type': 'command', 'command': command, 'timeout': timeout}]}
        return {'matcher': matcher, **hooks} if matcher else hooks

    edits = '^(apply_patch|Edit|Write)$' if codex else 'Edit|Write|MultiEdit'
    return {'SessionStart': group(60), 'PostToolUse': group(120, edits), 'Stop': group(300)}


def bound_hooks(data, codex=False):
    """The supplement's hooks, which exist only while a supplement is bound."""
    return supplement_hooks(REPO, codex) if data['selection']['mode'] == 'supplement' else {}


def merge_hooks(settings, hooks):
    """Replace this script's own hook groups, append them after every other one, which keeps
    the others' places (Codex trusts a hook by its place), and drop them when `hooks` is empty."""
    events = settings.get('hooks', {})
    for event in sorted(set(events) | set(hooks)):
        groups = [
            group
            for group in events.get(event, [])
            if not any(SUPPLEMENT_HOOK in hook.get('command', '') for hook in group.get('hooks', []))
        ]
        groups += [hooks[event]] if event in hooks else []
        if groups:
            events[event] = groups
        else:
            events.pop(event, None)
    if events:
        settings['hooks'] = events
    else:
        settings.pop('hooks', None)
    return settings


def merge_codex_hooks(text, hooks):
    result = json.loads(text) if text.strip() else {}
    original = copy.deepcopy(result)
    merge_hooks(result, hooks)
    if result == original:
        return text
    return json_text(result)


def claude_plugins(extra=None):
    """The Claude Code plugins to install, each with the GitHub repository of its marketplace:
    pstack and the supplement's `ai.claude_plugins`."""
    return {PSTACK_PLUGIN: PSTACK_REPOSITORY, **(extra or {})}


def merge_claude_settings(text, pstack, hooks=None, plugins=None):
    """`plugins` are the supplement's other Claude Code plugins, always enabled."""
    result = json.loads(text) if text.strip() else {}
    original = copy.deepcopy(result)
    declared = claude_plugins(plugins)
    result.setdefault('enabledPlugins', {}).update({**dict.fromkeys(declared, True), PSTACK_PLUGIN: pstack})
    marketplaces = result.setdefault('extraKnownMarketplaces', {})
    for plugin, repository in declared.items():
        marketplaces[plugin.partition('@')[2]] = {'source': {'source': 'github', 'repo': repository}}
    merge_hooks(result, hooks or {})
    if result == original and text.strip():
        return text
    return json_text(result)


def mcp_servers(servers, client):
    """The client's MCP entries, with ~/ expanded, and None for a server that is disabled or
    meant for other agents, which removes that named entry."""
    entries = {}
    for name, spec in servers.items():
        if not spec.get('enabled', True) or client not in spec.get('agents', [client]):
            entries[name] = None
            continue
        entry = {key: value for key, value in spec.items() if key not in ('enabled', 'agents')}
        if 'command' in entry:
            entry['command'] = os.path.expanduser(spec['command'])
            entry.setdefault('args', [])
        entries[name] = entry
    return entries


if __name__ == '__main__':
    text = sys.stdin.read()
    try:
        from shaffy.fastload import load_data

        data = load_data(REPO)['shaffy']
        enabled = data['settings']['ai'].get('pstack', {}).get('enabled')
        servers = mcp_servers(data['settings']['ai']['mcp_servers'], sys.argv[1])
        if sys.argv[1] == 'claude-settings':
            plugins = data['settings']['ai'].get('claude_plugins')
            output = merge_claude_settings(text, enabled, bound_hooks(data), plugins)
        elif sys.argv[1] == 'codex-hooks':
            output = merge_codex_hooks(text, bound_hooks(data, codex=True))
        elif sys.argv[1] == 'codex':
            output = merge_codex(text, servers, enabled)
        elif sys.argv[1] in MCP_ENTRY:
            output = merge_mcp_json(text, servers, sys.argv[1])
        else:
            raise ValueError(f'expected {", ".join(MCP_ENTRY)}, claude-settings, codex or codex-hooks')
    except Exception as error:  # refuse to rewrite the file on invalid settings
        sys.exit(f'merge-ai-config: cannot read the Shaffy OS settings: {error}')
    sys.stdout.write(output)
