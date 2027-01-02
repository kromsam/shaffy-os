# The supplement

A supplement holds one person's settings for Shaffy OS: identity, displays and
keyboards, folder names, endpoints, package choices, native configuration
fragments and personal files. Whatever it leaves out comes from the public
defaults in `defaults/config.yaml`; an installation bound with
`./bin/shaffy supplement attach --none` uses those defaults alone.
This document is the reference for its layout and for every setting it can
declare. How `./bin/shaffy` selects, freezes and applies it is described in
[the architecture](ARCHITECTURE.md).

## Layout

A supplement is a directory with a `config.yaml`, normally a private Git
repository with its own history and remote:

```text
my-supplement/
├── config.yaml     # the settings
├── overrides/      # native fragments named under `overrides`
├── assets/         # personal files named under `assets`
├── dotfiles/       # optional: your own chezmoi source, named by `dotfiles`
├── profiles/       # optional: profiles vendored by ./bin/shaffy profile, and their lock.json
├── tools/          # optional: personal helpers
├── tests/          # optional: their tests
├── docs/           # optional: their notes
├── denylist.txt    # private values that must never reach public files
└── .gitignore      # keeps credential files out of Git
```

Shaffy OS reads `config.yaml`, exactly the files it names under `overrides`
and `assets`, the files in the folder it names as `dotfiles`, and
`profiles/lock.json` with the files of each profile it lists under `profiles`.
Only the denylist test and the profile commands' scans also read
`denylist.txt`. Only `./bin/shaffy profile` writes `profiles/`
([profiles](PROFILES.md)). `overrides/`, `assets/` and
`dotfiles/` are conventions; any path inside the supplement works. A reference is relative to the supplement's root and must
resolve inside it after links are followed, so a link that leads out of the
supplement is refused. Nothing else in the directory, `tools/`, `tests/` and
`docs/` included, is read, captured or copied by an apply. A supplement's
`tools/` may change the machine where no setting reaches, such as its boot
configuration; they run only by hand, and an apply never starts them.
[Supplement suggestions](SUPPLEMENT-SUGGESTIONS.md) has patterns for such tools
and for what else a supplement can carry.

Keep the supplement beside the checkout, for example `~/Projects/shaffy-os` and
`~/Projects/my-supplement`, and start from the synthetic example, which brings
a `config.yaml`, a `.gitignore`, a `denylist.txt` and an optional
[CI workflow](#the-same-checks-as-this-repository):

```sh
cp -r ~/Projects/shaffy-os/supplement.example ~/Projects/my-supplement
git -C ~/Projects/my-supplement init
```

### Credentials and the denylist

The supplement holds identifiers and references, such as host names, a
server's public host key or the path of a public signing key, never passwords,
private keys or tokens ([AGENTS.md](../AGENTS.md#bringing-a-file-under-management)).
The example's `.gitignore` keeps the usual credential files (`*.password`,
`*.key`, `*.pem`, `.env`, `client.json`) out of its history.

`denylist.txt` lists the values that must never appear in the public
repository: one Python regular expression per line, matched case-insensitively,
with blank lines and lines starting with `#` ignored. The example's holds only
comments; write your own values in their place, for example:

```text
# The account and the machine
\bjdoe\b
\bexample-laptop\b
\bvault\.example\.com\b
```

`tests/test_export_denylist.py`, part of `./bin/shaffy selftest`, scans every
public file with these patterns and with the identifying values of the bound
settings: `supplement_id`, `identity.name` and `.email`, the backup host,
repository ID, server, user and host key, the Tailnet server and the Tailnet
address. It reports where a value matched,
never the value. It is skipped when no supplement is bound, when the bound one
has no `denylist.txt`, and under `selftest --skip-host`. A denylist with no
pattern adds nothing to the identifying values. `./bin/shaffy profile propose`
and `profile check` scan what you are about to share with the same rules
([fix it upstream](PROFILES.md#fix-it-upstream)).

## config.yaml

The smallest valid supplement is the one in `supplement.example/`; without its
explanatory comments, it reads:

```yaml
# yaml-language-server: $schema=../shaffy-os/schema/supplement.schema.json
---
schema_version: 1
supplement_id: my-desktop
```

- The first line lets an editor with the YAML language server check and
  complete the file against `schema/supplement.schema.json`, the schema the
  loader validates with. The path is relative to `config.yaml` and written for
  a copy beside a checkout named `shaffy-os`; elsewhere, adjust it. Shaffy OS
  itself ignores the comment.
- `schema_version` is `1`. A version this Shaffy OS does not know is refused.
- `supplement_id` names these settings wherever they live: lowercase letters,
  digits and hyphens, starting with a letter or digit, at most 63 characters.
  The binding records it. An apply refuses a bound supplement whose
  `supplement_id` has changed, and `supplement rebind --path` refuses a
  different one unless `--new-id` is given. It is not a credential.
- `minimum_release`, optional, is the oldest Shaffy OS release the supplement
  works with, as its tag: `vYYYY.MM.DD`, or `vYYYY.MM.DD.1` and so on for a
  later release that day. `check` and `apply` refuse a checkout whose newest
  release tag is older, before they report anything else, so a supplement that
  uses a newer field gets that message rather than an unknown key. Raise it
  when the supplement starts to depend on a release. A checkout of any branch
  counts as the last release it contains; `./bin/shaffy status` shows it.

The file is read as YAML 1.2 core: only `true` and `false` are booleans, so
`no` and `yes` stay strings, an unquoted `0600` is the number 600, and there
are no timestamps. Quote values that only look like numbers. A duplicate key is
an error. `./bin/shaffy lint --supplement` asks for `no` and `yes` in quotes,
so that no reader takes them for booleans.

### Absent, false and empty

- **Absent** means "not requested": the public default applies, or, where there
  is none, the feature stays off. The field reference below says which.
- **Mappings merge** with the defaults key by key. A supplement can change or
  add a key inside a default mapping, never delete one.
- **Scalars and lists replace** the default whole. An explicit `false` or an
  empty list is kept as written: `args: []` replaces a default argument list.
- **Invalid:** `key: null` (also written `key:` or `key: ~`), an empty section
  such as `desktop: {}`, an unknown key, a value of the wrong type or shape, and
  a reference to a file the supplement does not contain. The loader reports
  every problem at once, each with its file and key.

With profiles listed, the same rules hold layer by layer, except that
`packages.extra` and `lazyvim.extras` gather the items of every profile and of
`config.yaml` ([how layers combine](PROFILES.md#how-layers-combine)).

`./bin/shaffy check` validates the settings and renders the home for a
synthetic user; `./bin/shaffy data` prints the effective settings as JSON.

## Field reference

"Applied by" names the apply that uses a setting: the home apply
(`./bin/shaffy apply --home`), or a system role, run by
`./bin/shaffy apply --system` or alone with `--tags ROLE`. `./bin/shaffy diff`
shows home changes only.

### desktop

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `desktop.displays` | A list of Niri outputs: `name` (required; a connector such as `eDP-1`), `mode` (`WIDTHxHEIGHT` or `WIDTHxHEIGHT@RATE`), `scale` (above 0, at most 8) and `position: {x, y}` in logical pixels. | Niri configures outputs itself. | home |
| `desktop.keyboard` | XKB `layouts` (required), `variants` and `options`, each a comma-separated list. | Niri follows `localectl`. | home |
| `desktop.wallpaper` | `directory` for the picker and `image` for the default and initial wallpaper; each an absolute path or one starting with `~/`. | Noctalia's own wallpaper in `/usr/share/noctalia/assets/`. | home |
| `desktop.lock_screen.image` | The lock-screen background, a path. | The same wallpaper. | home |
| `desktop.browser` | The desktop entry that opens web links and HTML, such as `firefox.desktop`. | `zen.desktop` | `browser` |
| `desktop.boot_splash` | The Plymouth theme of the boot screen and the disk password prompt: its folder name under `/usr/share/plymouth/themes/`, installed before the apply that selects it, or `false` to leave Plymouth's selection alone. A theme selected by hand, such as one a supplement's tool installed, is refused until this setting names it; from then on the setting chooses. | `shaffy-os`, CachyOS's theme with a Shaffy OS wordmark ([boot splash](MACHINE-SETUP.md#boot-splash)). | `boot_splash` |

[Desktop setup](DESKTOP-SETUP.md#personal-settings) has an example, and
[keyboard setup](KEYBOARD-SETUP.md) covers layouts and key maps.

### folders

Standard directories follow the installation's XDG settings, in any language;
no `folders` block is needed. `folders` optionally overrides individual roles
with names relative to the home, preserving all unlisted XDG entries, as
[home folders](HOME-FOLDERS.md) describes.

### identity

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `identity.name`, `identity.email` | Git's `user.name` and `user.email` in `~/.config/git/config`. | No `[user]` section. | home |
| `identity.signing.key` | The public SSH key that signs commits, as a path starting with `~/` or `/`. Signing is switched on only while the file exists; `check` notes a missing key. | Commits are not signed. | home |

### ai

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `ai.pstack.enabled` | Global pstack activation for Claude Code and Codex (default true). False keeps the plugin installed and requires native project opt-in; new repos start off. | Public default applies. | home |
| `ai.mcp_servers.NAME` | An MCP server, `{enabled, command, args, env}` or, for a streamable HTTP server that runs on its own, `{enabled, url}`, merged into `~/.claude.json`, Claude Desktop's `~/.config/Claude/claude_desktop_config.json` and `~/.codex/config.toml`, and with the `antigravity` integration managed into Antigravity's `~/.gemini/config/mcp_config.json`. `enabled` defaults to `true`; `false` removes that named entry from every client. `agents` limits a server to the agents it lists (`claude-code`, `claude-desktop`, `codex`, `antigravity`) and removes that named entry from the others' files. Claude Desktop's file takes no `url` servers. A leading `~/` in `command` means the home. A name the defaults already have (`beeper`, `zotero`) is changed key by key; a new enabled name needs a `command` or a `url`. Other entries stay, and deleting a name from the supplement alone does not remove an existing entry. | The default `zotero` server; the default `beeper` server stays off until `enabled: true`. | home |
| `ai.claude_plugins` | Claude Code plugins beside pstack, each `PLUGIN@MARKETPLACE: OWNER/REPO`, the GitHub repository of its marketplace. The home apply enables each in `~/.claude/settings.json` and declares its marketplace; the workspace installer installs and updates it. Deleting a name leaves the plugin as it is ([other Claude Code plugins](WORKSPACE-TOOLS.md#other-claude-code-plugins)). | pstack alone. | home |

### lazyvim

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `lazyvim.extras` | LazyVim extras enabled beside the public ones, each by module name such as `lazyvim.plugins.extras.lang.ruby`, added to `~/.config/nvim/lazyvim.json`. `scripts/bootstrap-lazyvim.lua` installs the Mason tools they declare. A runtime an extra needs, such as Ruby, belongs in `overrides.mise`. `lazy-lock.json` pins the public extras' plugins only: an extra that brings plugins of its own, such as `lang.python`, leaves them unpinned, and lazy.nvim's additions to the lock show as drift until the next apply. | The public extras ([LazyVim](DESKTOP-APPLICATIONS.md#lazyvim)). | home |

### tailnet

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `tailnet.login_server` | The coordination server, `https://HOST` with an optional port: the admin link in Noctalia's Tailnet panel, and the server `scripts/login-tailnet.py` signs in with. | No admin link. | home |
| `tailnet.address` | This node's Tailnet address, IPv4 or IPv6. The system apply checks that the running client holds it. | Not checked. | `tailnet` |

The `tailnet` role acts only when the section is present: it enables
`tailscaled`, lets the target user operate the client, requires the machine to
be signed in, points `/etc/resolv.conf` at systemd-resolved's stub and accepts
the Tailnet's DNS and routes. Without the section it changes nothing.

### kde_connect

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `kde_connect.interface`, `kde_connect.subnet` | Both required: a network interface such as `wlan0` and a network such as `192.0.2.0/24`. The `kde_connect` role opens KDE Connect's ports, 1714 to 1764 over TCP and UDP, in an active ufw firewall for that network on that interface only. | No firewall opening; the packages are still installed. | `kde_connect` |

See [KDE Connect](KDE-CONNECT.md).

### localsend

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `localsend.interface`, `localsend.subnet` | Both required: a network interface such as `wlan0` and a network such as `192.0.2.0/24`. The `localsend` role opens LocalSend's port, 53317 over TCP and UDP, in an active ufw firewall for that network on that interface only. | No firewall opening: LocalSend can send, but other devices cannot find it or send to it. The `desktop` role still installs it. | `localsend` |

The rules carry the comment `shaffy LocalSend`. Removing the section stops later
applies from adding them but does not delete them; delete them with
`sudo ufw status numbered` and `sudo ufw delete NUMBER`, highest number first.

### login

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `login.autologin` | `true` makes SDDM start Niri without a second password after the disk is unlocked, and unlocks the keyring with the disk password. Refused unless `/` is on an encrypted device. | SDDM's normal password login. | `login` |

Automatic login is described in [login keyring](LOGIN-KEYRING.md).

### power

`power.hibernation` prepares hibernation: `swap_gib`, a whole number of GiB
about the size of the memory, sizes a swap file in a Btrfs subvolume `@swap` at
`/swap`, and the `power` role adds `resume=` and `resume_offset=` to the Limine
entries. It refuses a resume or a `/swap` it did not set up, and adopts an
existing `/swap/swapfile` of exactly that size. Removing the setting removes
the resume and the `/etc/fstab` lines and switches the file off, but keeps the
file. See [hibernation](POWER-MANAGEMENT.md#hibernation), including the
change to `/etc/default/limine` that recent installations need first.

`power.low_battery_hibernate` opts into direct hibernation on a critically low
battery. Set its `low_percent`, `critical_percent` and `action_percent` in
strictly descending order, each greater than zero and at most 100. Enable it
only after testing hibernation and resume on the machine. The `power` role
installs a UPower override; removing the setting removes that override on apply.
Without the setting, the packaged policy remains in control. See
[critical-battery hibernation](POWER-MANAGEMENT.md#critical-battery-hibernation)
for checks and sources.

`power.charge_limit` stops charging at `end` percent and, with `start`, charges
again only below `start` (`start` lower than `end`), on every battery that
supports a limit. The `power` role writes the levels for UPower and switches the
limit on; removing the setting removes its entry and switches the limit off
where the role switched it on ([battery charge limit](POWER-MANAGEMENT.md#battery-charge-limit)).

### backup

The home backup to a restic repository over SFTP: `host`, `tags` and
`repository` (with `sftp: {host, user, path, host_key}`, an optional `port` and,
once known, `id`) are required; `time`, `excludes` and `retention` are optional. Without the
section, the `restic-home` client, its configuration and its units are not
rendered. The `backup` integration switches the schedules on. The fields and the
lifecycle are in [home backup](HOME-BACKUP.md).

### packages

```yaml
packages:
  extra: [gimp, htop]    # also install these
  omit: [chromium, ttf-ms-fonts]  # leave these repository and AUR packages out
  remove: [nano]         # remove these
```

- `extra` installs repository packages that no public group in `defaults/packages/`
  contains. A package a group already installs is refused.
- `omit` leaves a group's repository or AUR package out of its installation request and never
  uninstalls it. A package that is in no group, or that its group lists as
  `required`, is refused.
- `remove` uninstalls exactly the listed packages with `pacman -R`, keeping
  their dependencies. A package that a group or `extra` still installs is
  refused (omit it as well), and so is one Shaffy OS itself runs on, such as
  `chezmoi`, `snapper` or `niri`.
- Pacman group names are refused in `extra` and `remove`; list the packages.

The `packages` role applies `extra` and `remove`; each group's role applies its
omissions. A package in the public retirement list,
`defaults/packages/retired.yml`, is removed unless `extra` asks for it. Nothing
is ever removed because it is missing from a list.

Package choices and home integrations have separate scopes. Omitting or
removing `zotero` does not change Zotero's home integration or the AI
clients' MCP entries. To remove that MCP connection on a home apply, set:

```yaml
ai:
  mcp_servers:
    zotero:
      enabled: false
```

### overrides

Where a setting is not enough, `overrides` names native fragments inside the
supplement. They are trusted configuration and may run commands: a Fish
fragment runs in every shell, and a Niri fragment can start programs.

| Setting | Scope | Rendered as | Precedence |
| --- | --- | --- | --- |
| `overrides.niri` | home | `~/.config/niri/user.kdl` | Included last by `config.kdl`, so its bindings replace public ones of the same key. Niri adds `output` blocks and other multipart sections instead of merging them, so leave outputs to `desktop.displays`. |
| `overrides.noctalia` | home | `~/.config/noctalia/97-supplement.toml` | After the public fragments and the profiles' `96-profile-*` files, before `99-runtime.toml`, an unmanaged `config.toml` and Noctalia's state, which win for a key they also set. |
| `overrides.fish` | home | `~/.config/fish/supplement.fish` | Sourced at the end of `config.fish`, after `conf.d/`, so it can replace functions defined there. |
| `overrides.alacritty` | home | `~/.config/alacritty/supplement.toml` | The last import, so it wins over the generated colours and `shaffy.toml`. |
| `overrides.mise` | home | `~/.config/mise/conf.d/90-supplement.toml` | Loaded beside `config.toml`, which wins for a key both set: the fragment adds personal runtimes and settings but cannot change a public tool's `latest` selector. It loads after the profiles' `80-profile-*` files in the same folder, so it wins a tool or setting they also name. The workspace installer, and so `./bin/shaffy update`, installs the tools of every file there with the public ones. |
| `overrides.keyboard_hwdb` | system | `/etc/udev/hwdb.d/90-shaffy-keyboard.hwdb` | Keyboard key maps for systemd's hardware database, installed by the `keyboard` role (see [keyboard setup](KEYBOARD-SETUP.md)). The file holds the profiles' maps first and the supplement's last, so its entries win. |

A home fragment renders into a file that stays when the setting is removed:
the next apply empties it instead of deleting it. A profile's fragment has a
file of its own, which the next apply deletes once no listed profile sets it
([removing a profile](PROFILES.md#removing-a-profile)). A fragment the settings name
but the supplement lacks fails validation. The system fragment is read as text
of at most 65,536 characters when the settings are loaded and travels inside
them, so the system apply reads it from its verified copy and root never opens
the supplement. [Desktop setup](DESKTOP-SETUP.md#override-layers) lists
Noctalia's full loading order and an example.

### assets

Personal files, such as fonts, pictures and launchers, are copied into the
home. Each key is a target under `~/`; each value is a file inside the
supplement, or `{file, executable, private}`:

```yaml
assets:
  "~/.local/share/fonts/Example-Regular.otf": assets/fonts/Example-Regular.otf
  "~/Pictures/Wallpapers/harbour.jpg": assets/wallpapers/harbour.jpg
  "~/.local/bin/example-launcher": {file: assets/bin/example-launcher, executable: true}
  "~/.config/example/hosts.conf": {file: assets/example/hosts.conf, private: true}
```

- The home apply copies each file from the operation's capture and checks it
  against its SHA-256. `executable: true` installs it with mode 0755;
  `private: true` removes group and world access.
- One entry is one file. A target may not contain `.` or `..` components, a
  double slash, control characters, `"` or `\`. Nor may it lie where profile
  fragments go, such as `~/.config/fish/profiles/*.fish` or
  `~/.config/mise/conf.d/80-profile-*.toml` ([profiles](PROFILES.md#what-a-profile-may-set)):
  an apply deletes a file there that no profile sets.
- `check` and the preflight of every home apply refuse, before anything is
  written, a target that is a real folder, a target whose path runs through a
  link or a file, a target the public source already manages, and a target
  under the files of an integration that is not managed, where it would never
  be installed.
- A changed source file replaces the target at the next apply, which keeps the
  previous version in its run's copies. Removing an entry stops managing the
  file and leaves it in place.

Assets suit small files that belong to the settings. A large or changing
collection, such as a synchronized wallpaper folder, stays with its sync
client; point `desktop.wallpaper.directory` at it instead.

### dotfiles

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `dotfiles` | A chezmoi source of your own: a folder inside the supplement, relative to its root, such as `dotfiles`, but not the supplement itself. The home apply applies it after Shaffy OS's own home, as a second chezmoi pass in the same operation. It refuses dotfiles that use a feature this version does not support, or that would manage anything Shaffy OS can manage. | No second pass. | home |

[Bring your own dotfiles](#bring-your-own-dotfiles) describes the setup, what
this version supports and where the dotfiles may write.

### profiles

| Key | Value and effect | Without it | Applied by |
| --- | --- | --- | --- |
| `profiles` | The profiles this supplement uses, each `OWNER/NAME`, vendored under `profiles/OWNER/NAME/` by `./bin/shaffy profile add`. They apply in list order, between the public defaults and `config.yaml`, which wins ([how layers combine](PROFILES.md#how-layers-combine)). A listed profile that is not vendored, or whose copy differs from `profiles/lock.json`, fails validation, as does a profile that requires an integration this file does not set to `managed`. | No profile applies; a vendored profile that is not listed is read by nothing. | the apply that applies each setting a profile sets |

[Profiles](PROFILES.md) describes how to add, update, remove and share them.

### integrations

Optional integrations are listed in `defaults/integrations.yml`. Each renders
its files and creates its activation only while the supplement asks for it:

| Integration | What it manages |
| --- | --- |
| `antigravity` | Antigravity's MCP servers, the same as Claude Code's and Codex's, for a supplement that installs Antigravity. |
| `backup` | The daily verified home backup, weekly maintenance and monthly full check, as user timers. Needs the `backup` settings. |
| `nextcloud` | The Nextcloud client's login autostart entry. |
| `reaper` | REAPER's PipeWire audio settings and the yabridge configuration. |
| `ssh` | The SSH client configuration and the Proton Pass desktop SSH agent. Prepare the app and keys before enabling it; see [SSH setup](SSH.md). |
| `syncthing` | Syncthing's user service. |
| `zettlr` | Two of Zettlr's settings: the packaged Pandoc instead of the bundled one, and no toolbar in distraction-free mode. With `zotero` managed too, its citation library is Better BibTeX's export. |
| `zotero` | Zotero's profile, the library location, the local API the MCP server reads, Better BibTeX and the folder it exports to ([writing tools](DESKTOP-APPLICATIONS.md#writing-tools)). |

```yaml
integrations:
  syncthing: managed
  nextcloud: disabled
  zettlr: released
```

| State | Effect |
| --- | --- |
| absent | Never managed: left alone. Once managed, removing the key is refused until it is set to `disabled` or `released`. |
| `managed` | Its files render, its activation is created, and the ownership ledger (`~/.local/state/shaffy/ledger.json`) records that activation. |
| `disabled` | Its files are no longer rendered but stay in place; the apply removes exactly the wants links and autostart entries the ledger recorded. Configuration keys in files the application writes, and all application data, stay. |
| `released` | Shaffy OS stops tracking it and leaves files, activation and data as they are. |

- An integration that is already active on the machine, from before Shaffy OS
  or from another installation, is refused as `managed` until
  `./bin/shaffy integration NAME adopt` records the existing activation.
  `./bin/shaffy integration NAME release` removes its ledger entry and changes
  nothing else.
- Some integrations have preconditions. `zotero` is adopted only once the
  existing profile has been moved to the managed name (see
  [maintenance](MAINTENANCE.md#integrations)). `backup` activates only after
  one backup of the configured repository has been made and verified by hand:
  until then an apply installs the client, leaves the timers out and says why.
- `./bin/shaffy status`, `diff`, `supplement attach` and `rebind` show what the
  next apply would change, defer or refuse. The ledger is keyed by integration,
  not by supplement, so a rebind keeps ownership.

The ledger's format and transitions are described in
[the architecture](ARCHITECTURE.md#ownership-ledger).

## Bring your own dotfiles

If you keep your dotfiles as a chezmoi source, the supplement can carry it, and
`./bin/shaffy apply --home` applies it after Shaffy OS's own home, in the same
operation: one capture, one snapshot pair, copies of every target either pass
changes, and `--resume` and `--abandon` as for any home apply. Shaffy OS runs
that second pass with a configuration, a state file and a cache of its own, and
never reads `~/.config/chezmoi`. Before anything is written, it refuses
dotfiles that use a feature this version does not support, or that would
create, change or remove anything Shaffy OS can manage.

### Set it up

The dotfiles are a folder inside the supplement, named by `dotfiles: dotfiles`
in `config.yaml`:

```text
my-supplement/
├── config.yaml
└── dotfiles/
    ├── .chezmoiignore                    # README.md and the like
    ├── .chezmoidata.yaml                 # your own template data
    ├── .chezmoitemplates/
    ├── README.md
    ├── dot_config/
    │   ├── example/settings.toml.tmpl
    │   └── fish/conf.d/50-example.fish   # a drop-in beside Shaffy OS's files
    └── private_dot_local/                # repeats Shaffy OS's private ~/.local
        └── private_share/example/.keep
```

To keep the dotfiles in a repository of their own, add it to the supplement as
a Git submodule:

```sh
git -C ~/Projects/my-supplement submodule add REMOTE dotfiles
```

A fresh clone of the supplement then needs `git submodule update --init`:
until then the folder is empty, and Shaffy OS refuses it and names that
command. The supplement's CI checks out its submodules too; when the
submodule's repository is private, give the supplement's repository a
`SUBMODULES_TOKEN` secret that can read both, and pass it on as
`supplement.example/.github/workflows/shaffy.yml` does.

Every apply copies the folder into its capture, as it copies the files
`config.yaml` names ([what an apply captures](#what-an-apply-captures)), and
applies that copy. The copy takes:

- every file except `.git`, which a clone or a submodule keeps there;
- a link inside the folder must lead to a regular file inside the supplement,
  and is copied as that file's content; for a link in the home, use a
  `symlink_` entry;
- at most 10,000 files and 64 MiB, because every apply copies them and the
  newest ten runs are kept;
- no empty folders, as Git does not track them either: keep one with a `.keep`
  file, which chezmoi ignores as it ignores every name that starts with a dot
  other than its own `.chezmoi` names. An empty folder inside an `exact_`
  folder is not captured, so the apply deletes it from the home, after copying
  it first; a `.keep` file keeps it.

### Move an existing chezmoi setup in

1. Put the source in the supplement, as a submodule or by moving the folder in,
   and set `dotfiles: dotfiles`.
2. Run `./bin/shaffy check`. It names every feature this version refuses and
   every target the dotfiles share with Shaffy OS, each with what to do
   instead:
   - move the `[data]` of plain chezmoi's configuration into
     `.chezmoidata.yaml` in the dotfiles, as that configuration is never read;
   - replace scripts: packages go in `packages.extra`, tools and runtimes in
     `overrides.mise`;
   - move content of a file Shaffy OS owns into its fragment, such as
     `overrides.fish` or `overrides.niri`, or into a drop-in of your own;
   - keep encrypted files out, as secrets stay out of the supplement.
3. Move plain chezmoi's configuration and source aside:
   `~/.config/chezmoi/chezmoi.*` and `~/.local/share/chezmoi`. While they exist,
   `check` notes them, because a plain `chezmoi apply` would still apply them: a
   second way to change the home.
4. Run `./bin/shaffy diff`, then `./bin/shaffy apply --home`.

### What this version supports

| Feature | This version | Why, or what to do instead |
| --- | --- | --- |
| Files, folders and templates; `dot_`, `private_`, `readonly_`, `executable_`, `empty_` and `literal_` | Supported | |
| `create_` and `modify_` | Supported | Each names one target, which the apply copies before it changes. A `modify_` entry is trusted code, like `overrides.fish`, and the render proves that a second run changes nothing. |
| `symlink_` | Supported | A link that leads into the captured source is refused, because that copy is pruned later. |
| `remove_` | Supported | Each names one target; one at or above a target Shaffy OS manages is refused. |
| `exact_` folders | Supported where Shaffy OS has nothing | An exact folder deletes what it does not name. |
| `.chezmoiignore`, `.chezmoidata.<format>` or `.chezmoidata/`, `.chezmoitemplates/`, `.chezmoiversion` | Supported | They shape the dotfiles' pass alone. |
| `.chezmoiroot` | Supported at the top of the dotfiles | The folder it names must lie inside the dotfiles; a `.chezmoiroot` below the top is refused. |
| `.chezmoi.<format>.tmpl` | Ignored | Only `chezmoi init` reads it, and Shaffy OS writes the pass's configuration. A repository shared with other machines can keep it. |
| `run_` scripts and `.chezmoiscripts/` | Refused | A script can change any file without the apply copying it first. Declare packages in `packages.extra` and tools in `overrides.mise`. |
| `encrypted_` files | Refused | Secrets stay outside the supplement, and decrypting needs an identity the apply does not have. |
| `.chezmoiexternal.<format>` and `.chezmoiexternals/` | Refused | Their download at apply time is not captured, and their targets are unknown until it runs. Add the files to the dotfiles. |
| `external_` folders | Refused | chezmoi reads their entries without prefixes, so this version cannot check them. Drop `external_`, and start a name that looks like a prefix with `literal_`. |
| `.chezmoiremove` | Refused | It removes by pattern, which can reach targets Shaffy OS creates later. Name each file to remove with a `remove_` entry. |
| Any other name that starts with `.chezmoi` | Refused | This version does not know what chezmoi does with it. |

The refusals cover the whole tree, entries your `.chezmoiignore` skips
included, and are read from the file names before chezmoi reads the tree, so a
refused feature never runs and the answer does not depend on the machine. A
repository shared with other machines that uses a refused feature anywhere
needs a branch of its own for Shaffy OS.

### Where the dotfiles may write

The dotfiles may not create, change or remove anything Shaffy OS can manage
under any settings, not only under yours, so a setting changed later never
sets the two passes against each other. Shaffy OS claims:

- every target of its public source, files it only writes once (`create_`)
  and targets it has retired included, and the desktop key helper
  `~/.local/bin/shaffy-desktop-key`;
- the files the `overrides` fragments render into, whether you set them or
  not, and the targets of your `assets`;
- the targets of every integration in any state but `released`, as below;
- its state folder `~/.local/state/shaffy/` and its cache `~/.cache/shaffy/`,
  and plain chezmoi's configuration and source folders, `~/.config/chezmoi/`
  and `~/.local/share/chezmoi/`, with everything they hold.

Folders have rules of their own:

- A folder that Shaffy OS's source names must be repeated with the same
  `private_` and `readonly_` prefixes, or each apply would change its mode
  back and forth: `~/.local` is `private_dot_local`, `~/.local/share` is
  `private_dot_local/private_share`, and `~/.config` is a plain `dot_config`.
  `check` names the prefixes a folder needs.
- A folder that Shaffy OS only creates on the way to a file, such as
  `~/Wallpapers` for an asset, accepts any mode.
- Neither may be replaced by a file or a link, made `exact_`, or removed with
  `remove_`.

Each refusal names the target, its owner (`upstream` with the file in this
repository, `overrides.NAME`, `assets` or `integration NAME`) and what to do
instead.

Drop-ins are the intended way to extend Shaffy OS's configuration: a file of
your own in `~/.config/fish/conf.d/`, `~/.config/mise/conf.d/` or
`~/.config/environment.d/` is read beside Shaffy OS's. Niri reads only the
files `config.kdl` includes, so a Niri file in the dotfiles takes an `include`
line in the `overrides.niri` fragment. The check compares paths alone: a file
a program reads beside or before Shaffy OS's, such as `~/.gitconfig` beside
`~/.config/git/config`, is allowed and is your choice.

An integration in state `released` no longer claims its targets, as you have
taken them over, so the dotfiles may manage them: after
`integrations.ssh: released`, `~/.ssh/config` can come from the dotfiles.
`~/.ssh` itself stays Shaffy OS's private folder, so the dotfiles name it
`private_dot_ssh`. Set the integration to `managed` or `disabled` again and the
refusal returns, naming the integration.

### Templates

The dotfiles' templates read Shaffy OS's effective settings as
`.shaffy.settings`, the `settings` that `./bin/shaffy data` prints, for example
`{{ .shaffy.settings.identity.email }}`. During an apply they come from the
capture. The key `shaffy` is reserved: a `shaffy` key in your `.chezmoidata`
is overridden. Data that a `.chezmoi.<format>.tmpl` would have prompted for
comes from `.chezmoidata` or from the settings.

The pass runs without a terminal (`--no-tty`), so a prompt is an error, and
without any `SHAFFY_` variable. Before every apply, and in `check`, the
templates also render in the sandbox, for a synthetic user on a synthetic host
without network or session: a template that needs a password manager, the
network or a session fails there. A branch on the host or the user renders its
synthetic variant in the sandbox; the overlap check and the apply use this
machine.

### Check, diff and status

The commands cover the dotfiles, and there is no other command:

- `./bin/shaffy check` reports what the dotfiles use that this version
  refuses and every overlap, renders both passes in the sandbox, and notes
  leftovers of plain chezmoi.
- `./bin/shaffy diff` shows Shaffy OS's diff, then the dotfiles' under a
  header of its own; `diff PATH` goes to the pass that manages `PATH`.
- `./bin/shaffy apply --home` also reports how many of the changed targets
  were the dotfiles'.
- `./bin/shaffy status` prints
  `Dotfiles: dotfiles in the supplement; chezmoi state PATH`, or
  `Dotfiles: none`, and then `Dotfiles drift`.

### Removing files or the dotfiles

- A file you drop from the dotfiles is no longer managed and stays in place,
  as an asset does. In an `exact_` folder it is deleted, and the run's copies
  keep it. To delete a file, name it with a `remove_` entry.
- Without the `dotfiles` setting, the second pass no longer runs. Everything
  it wrote stays in place, unmanaged and without drift, and its state file
  stays unused until the setting returns. `status` says `Dotfiles: none` and
  notes the state file that remains.
- When the setting names another folder, targets the new folder lacks stay in
  place by the same rule.
- A dotfiles folder that disappears or empties while the setting remains fails
  validation or the capture, as a missing fragment does.
- When a Shaffy OS release starts to manage a target your dotfiles hold, the
  next apply refuses and names it until the dotfiles drop it.
- An unfinished operation finishes from its own capture, whatever the
  supplement says by then.

### Apply them only through Shaffy OS

A plain `chezmoi apply` of the dotfiles folder is not supported. It bypasses
the capture, the snapshots, the copies and the overlap check, and uses plain
chezmoi's configuration and state, which Shaffy OS never reads. Shaffy OS
cannot put its guards into your source, so nothing stops it: what it writes
differently shows as `Dotfiles drift`, and the next apply writes the dotfiles'
version back. Reading is fine:
`chezmoi --source ~/Projects/my-supplement/dotfiles source-path PATH` names the
source of a target, unless your ignore rules read `.shaffy.settings`, which
plain chezmoi lacks.

## Binding

An installation applies the supplement it is bound to. Bind once, from the
checkout:

```sh
./bin/shaffy check --supplement ~/Projects/my-supplement
./bin/shaffy supplement attach --supplement ~/Projects/my-supplement
```

`attach` records the supplement's resolved path, its `supplement_id` and the
checkout in `~/.local/state/shaffy/binding.json`, and applies nothing.
`supplement attach --none` binds to the public defaults on purpose. From then on
`check`, `diff`, `apply` and `status` use the bound supplement without naming
it. `check`, `data` and `diff` accept `--supplement PATH` or
`--without-supplement` to try other settings, and `diff` previews them from a
frozen copy. An apply only ever uses the bound supplement; `apply --supplement
PATH` must name it.

A binding changes only on purpose:

```sh
./bin/shaffy supplement rebind --path ~/Projects/my-supplement   # the supplement moved
./bin/shaffy supplement rebind --path PATH --new-id              # accept another supplement_id
./bin/shaffy supplement rebind --checkout ~/Projects/shaffy-os   # apply from another checkout
```

To apply once from a checkout other than the bound one, run the apply in that
checkout and name it with `--checkout PATH`; the journal records the override
and the binding stays. A bound supplement that is missing or invalid makes every
command fail; nothing falls back to the defaults. When an earlier system apply
left a root record that the user record does not know, for example after the
home was restored, `supplement attach --supplement PATH --adopt-system-record`
(or `--none --adopt-system-record`) recognises it. Add `--new-id` when that
record was made with another supplement than the one you want now (see
[the architecture](ARCHITECTURE.md#selection-and-binding)).

## What an apply captures

Every apply freezes the supplement before it reads it. `config.yaml`, each
file it names, every file in the `dotfiles` folder, `profiles/lock.json` and
the files of each listed profile are copied into
`~/.local/state/shaffy/runs/<op>/capture/supplement/`, readable by the user
only, under the paths `config.yaml` writes and with the content they resolve to;
the capture's manifest records the SHA-256 of each file and a digest of the
effective settings. Rendering, validation, the dotfiles' chezmoi pass and, for
a system apply, root's verified copy under `/var/lib/shaffy/ops/<op>/` read
that capture, never the live supplement. Therefore:

- a supplement that changes while it is copied is refused, and an edit made
  during an apply waits for the next one;
- `./bin/shaffy apply --resume` finishes an interrupted operation from its own
  capture, whatever the supplement says by then;
- captures are private copies of the settings, which is one more reason to keep
  credentials out of the supplement. A completed home apply prunes completed
  runs beyond the newest ten; the runs of unfinished or abandoned operations
  are never pruned.

`check` and `diff --supplement PATH` take the same kind of capture and remove it
afterwards. The protocol is described in
[the architecture](ARCHITECTURE.md#capture).

## Changing settings

Edit the supplement ([the rule](../AGENTS.md#the-rule)), then review and apply:

```sh
./bin/shaffy check                        # validate the settings and a sandboxed render
./bin/shaffy lint --supplement [--fix]    # its settings, fragments, scripts and documents (STYLE.md)
./bin/shaffy diff                         # what the home apply would change
./bin/shaffy apply --home
./bin/shaffy apply --system --tags ROLE   # for a setting a system role applies
```

A second apply should change nothing. Commit the change in the supplement's own
repository, new fragments and assets included.

### The same checks as this repository

A supplement's own files, its tools, tests, launchers and notes, follow
[STYLE.md](../STYLE.md) like this repository's. It needs no configuration of its
own for that:

- `./bin/shaffy lint --supplement` lints the bound supplement, or the one named
  after it, giving every tool this checkout's configuration.
- While a supplement is bound, the home apply adds a hook to Claude Code's and
  Codex's user settings, after any hooks already there. In a session inside the
  supplement it formats each file the agent edits and hands what the linters
  find back to it, as this repository's own hooks do; anywhere else it does
  nothing.
- `.github/workflows/supplement.yml` is a reusable workflow that checks a
  supplement in its own repository against the released `main`: the settings
  and the home they render, the lint, the supplement's tests under `tests/` and
  a secret scan of its history. `supplement.example/.github/workflows/shaffy.yml`,
  which a copy of the example already holds, calls it on every push to a
  supplement on GitHub; it needs no secret. The workflow is optional:
  `./bin/shaffy check` validates the same settings on the machine.

Deployed files never go back into the public `home/` source
([bringing a file under management](../AGENTS.md#bringing-a-file-under-management)),
and a personal need that no setting covers is a public change
([AGENTS.md](../AGENTS.md#decide-first-whether-the-value-is-personal)).

## Recovery

- Undo a change by reverting it in the supplement and applying again.
- A refused apply has written nothing; fix what its message names and run it
  again.
- To restore individual files from before an apply, use the snapper pair and
  the copies the apply reported (for an unfinished operation,
  `./bin/shaffy status` names them; see
  [the architecture](ARCHITECTURE.md#recovery)). Keep the supplement in step, or
  the next apply brings the change back.
- A supplement that moved is followed with
  `./bin/shaffy supplement rebind --path NEW_PATH`.
- A lost supplement is restored from its own remote. The capture of the last
  apply, `~/.local/state/shaffy/runs/<op>/capture/supplement/`, also holds
  `config.yaml`, every file it named and the dotfiles' files, but not the rest
  of the repository.
