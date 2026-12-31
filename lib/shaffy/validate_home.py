"""Validate a rendered home with each application's own checker."""

import json
from pathlib import Path
import re
import shutil
import subprocess
import tomllib

ANSI = re.compile(r'\x1b\[[0-9;]*m')
# Noctalia fetches plugins from its sources at runtime, so a rendered home has
# none: their settings and their widgets (types written author/plugin:entry) are expected
# to be unknown there. Built-in widgets and everything else must still validate.
NOCTALIA_EXPECTED = re.compile(
    r'plugin_settings\.[^:\s]+: no loaded plugin with this id'
    r'|widget\.[^:\s]+: unrecognized widget type "[^"/\s]+/[^"\s]+"'
)
SKIP_DIRS = {'.cache', '__pycache__'}


def _run(command, timeout=60):
    """Its exit status and output; a program that hangs or cannot start is a failure with that as its output."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 1, f'{command[0]} did not finish within {timeout} seconds'
    except OSError as error:
        return 1, f'{command[0]} did not run: {error}'
    return result.returncode, ANSI.sub('', result.stdout + result.stderr).strip()


def _tail(text, lines=8):
    return '\n'.join(text.splitlines()[-lines:])


def _plugin_widgets(folder):
    """The names of the widgets that a plugin provides, in Noctalia's configuration."""
    names = set()
    for path in folder.glob('*.toml'):
        try:
            widgets = tomllib.loads(path.read_text()).get('widget', {})
        except OSError, ValueError:
            continue  # Noctalia names the error
        names |= {name for name, widget in widgets.items() if '/' in str(widget.get('type', ''))}
    return names


def validate_desktop(home):
    """Niri and Noctalia, checked by the applications themselves."""
    home = Path(home)
    problems = []
    niri = home / '.config/niri/config.kdl'
    if niri.exists():
        code, output = _run(['niri', 'validate', '-c', str(niri)])
        if code:
            problems.append('niri: ' + _tail(output))
    noctalia = home / '.config/noctalia'
    if noctalia.is_dir():
        code, output = _run(['noctalia', 'config', 'validate', str(noctalia)])
        # Noctalia updates its plugins by itself, and a new version can drop a setting of its widget.
        dropped = tuple(f': widget.{name}.' for name in _plugin_widgets(noctalia))
        unexpected = [
            line
            for line in output.splitlines()
            if re.search(r'\bWARN', line)
            and not NOCTALIA_EXPECTED.search(line)
            and not (line.endswith(': unknown setting') and any(name in line for name in dropped))
        ]
        if code or unexpected:
            problems.append('noctalia: ' + ('\n'.join(unexpected) or _tail(output)))
    return problems


def validate_alacritty(home):
    """Every TOML file Alacritty imports from ~/.config/alacritty parses, the dotfiles' too."""
    home = Path(home)
    problems = []
    for path in sorted((home / '.config/alacritty').rglob('*.toml')):
        try:
            tomllib.loads(path.read_text())
        except (OSError, ValueError) as error:
            problems.append(f'{path.relative_to(home)}: {type(error).__name__}: {error}')
    return problems


def validate_applied(home):
    """The real home after an apply: the desktop, and Alacritty with its generated imports."""
    return validate_desktop(home) + validate_alacritty(home)


def validate_home(home, checkout, foreign=frozenset()):
    """A rendered home: the desktop, Alacritty, Fish, tmux, desktop entries and every TOML, JSON and YAML file.

    The programs' own checks see the whole home, as the programs read the dotfiles' drop-ins too.
    The generic parse skips FOREIGN, the dotfiles' targets: they may be JSONC, say, or YAML that
    these parsers reject and their programs accept.
    """
    home, checkout = Path(home), Path(checkout)
    problems = validate_desktop(home) + validate_alacritty(home)
    for script in sorted((home / '.config/fish').rglob('*.fish')):
        code, output = _run(['fish', '--no-execute', str(script)])
        if code:
            problems.append(f'fish: {script.relative_to(home)}: {_tail(output, 3)}')
    tmux = home / '.config/tmux/tmux.conf'
    if tmux.exists() and shutil.which('tmux'):
        code, output = _run(['/usr/bin/python3', str(checkout / 'scripts/validate-tmux-config.py'), str(tmux)])
        if code:
            problems.append('tmux: ' + _tail(output))
    if shutil.which('desktop-file-validate'):
        for entry in sorted(home.rglob('*.desktop')):
            if not SKIP_DIRS & set(entry.relative_to(home).parts):
                code, output = _run(['desktop-file-validate', str(entry)])
                if code:
                    problems.append(f'desktop entry: {entry.relative_to(home)}: {_tail(output, 3)}')
    for path in sorted(home.rglob('*')):
        relative = path.relative_to(home)
        if SKIP_DIRS & set(relative.parts) or not path.is_file() or path.is_symlink() or str(relative) in foreign:
            continue
        if relative.parts[:2] == ('.config', 'alacritty'):
            continue  # validate_alacritty has read it
        try:
            if path.suffix == '.toml':
                tomllib.loads(path.read_text())
            elif path.suffix == '.json':
                json.loads(path.read_text())
            elif path.suffix in ('.yaml', '.yml'):
                import yaml

                yaml.safe_load(path.read_text())
        except Exception as error:  # report any parser's error with the file
            problems.append(f'{path.relative_to(home)}: {type(error).__name__}: {error}')
    return problems
