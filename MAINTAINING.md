# Maintaining Shaffy OS

What the maintainers do beyond [the contract](AGENTS.md) every contributor
follows: integrating changes, releasing them, keeping the repository's pins
and transitions current and retiring workarounds once upstream fixes them.

## Branches and releases

`main` holds the releases and `dev` the integrated changes. Pull requests target
`dev`. Maintainers work on `dev` in a separate worktree, so the checkout their
own machine is bound to stays on `main`; a `workshop` worktree started from
`main` can hold a quick experiment on the machine, and whatever should stay is
carried to `dev`. Try either on the machine with `./bin/shaffy apply
--checkout PATH`, run in its worktree. Never commit to `main` directly, and
delete a branch once it is merged.

A release merges `dev` into `main` once its self-test and CI pass:

1. Fast-forward `main` to `dev`.
2. Tag the new `main` with a signed tag named after the day, `vYYYY.MM.DD`
   (`vYYYY.MM.DD.1` and so on for another release that day). The tag is the
   release that `minimum_release` in a supplement names, and that
   `./bin/shaffy status` reports (`lib/shaffy/source.py`).
3. Push `main` with the tag, and publish a GitHub release from the tag. Its
   notes say what changes for an installation, and what a supplement must
   change with it.

## GitHub settings

`infra/github` holds the repository's GitHub settings as OpenTofu code: the
repository itself, vulnerability alerts, Dependabot security updates, the
Actions and workflow permissions, and three rulesets. One protects `main` and
`dev` from deletion and force pushes. One requires the `selftest` and `system`
jobs on `main`. One keeps the release tags (`v*`) from deletion and update.
There are no bypass actors and no pull request rule, because a release
fast-forwards `main` to a tested `dev` commit and the maintainer pushes to `dev`
directly. Labels, releases, tags and secrets are not managed.

Private vulnerability reporting is enabled on the repository by hand. The
provider (6.13.0) has no resource for it, so the code does not hold it.

The runner takes a token from the environment. Make a fine-grained personal
access token with the resource owner `kromsam`, for `kromsam/shaffy-os` alone,
and the repository permission Administration set to read and write. Metadata
read comes with it. Export it, then run the runner from the repository root:

```sh
export GITHUB_TOKEN=...
scripts/github-settings.sh init
scripts/github-settings.sh plan
scripts/github-settings.sh apply
```

The state lives in `~/.local/state/shaffy-os-infra/github.tfstate`, outside
every checkout. It holds only settings that GitHub shows publicly, so it is not
encrypted and it is disposable. When it is lost, run `init` again. The import
blocks in `infra/github/imports.tf` rebuild it from GitHub. The first plan of a
rebuilt state shows the imports and one in-place update on `github_repository`.
That update only records the two OpenTofu-side flags `archive_on_destroy` and
`ignore_vulnerability_alerts_during_read`. Anything else in the plan is drift to
understand before an apply.

Plan and apply are the maintainer's. The runner refuses under an agent.

`infra/github/tests/protections.tftest.hcl` runs in CI with `tofu test` against
a mocked provider. It needs no credentials. It fails when a change allows the
deletion or force push of `main` or `dev`, drops the `selftest` or `system`
check from `main`, drops the deletion or update rule of the `v*` tags, adds a
bypass actor or sets an enforcement other than `active`. The test turns the
import blocks off with `import_existing`, because `tofu test` cannot run them.
Run it locally with `MISE_ENV=dev mise exec -- tofu -chdir=infra/github test`
after `init -backend=false -lockfile=readonly`.

OpenTofu pins the same version in `infra/github/versions.tf` and
`mise.dev.toml`, and the provider in `versions.tf` and `.terraform.lock.hcl`.

## Pins and transitions

This repository pins what it cannot take as `latest`: the Ansible collections,
the Yaru icons, the Better BibTeX release a new Zotero profile gets, yabridge's
revision, the CI container and its checkout action, the LazyVim plugin lock and
ruff's Python target, which follows the system Python. Packages and mise tools
have no pins here. `./bin/shaffy outdated` reports the pins that are behind and
the transitions whose `Remove after` date has passed. Look about once a month,
and raise the pins on `dev`:

```sh
# in the dev worktree
python3 scripts/refresh-pins.py --check   # what is behind; changes nothing
python3 scripts/refresh-pins.py           # raise every pin it can
git diff
./bin/shaffy selftest
```

The script refuses to change `main`. For each pin it takes the newest stable
release, at least three days old where the upstream records a date (Galaxy
does), recomputes the SHA-256 of a download that is checked against one, and
rewrites every file that names the pin, the docs included. The CI container
follows `cachyos/cachyos:latest`, and the checkout action its newest release
tag. A pin it cannot raise is reported and left as it was, and the run then
exits with an error.

The LazyVim lock counts as behind 30 days after its last commit; pass
`--lazyvim` to refresh it sooner. The script copies the Neovim configuration
into a throwaway home, lets every plugin move with `SHAFFY_LAZY_REFRESH` set
(`lua/config/lazy.lua` otherwise holds each plugin to the lock), runs
`Lazy! sync` twice, because LazyVim discovers some plugins only once it is
installed, and keeps the lock that results. It names plugins that were added
or removed.

Renovate (`.github/renovate.json5`) opens one pull request a week against `dev`
with the pins that a version number or a digest alone moves: the CI container,
the checkout action, OpenTofu and its GitHub provider. A person merges it.
Renovate never raises the Ansible collections, because a system apply runs them
as root: `refresh-pins.py` does, and you review the diff. Renovate reads its
configuration from `main`, so a change to it works from the next release.

yabridge is reported only. `scripts/build-audio-bridge.sh` builds the official
`new-wine10-embedding` branch at the revision it names, because the stable
release's GUI embedding does not work with newer Wine. To take a newer
revision, read the upstream changes since the pinned one, set `revision=` in
the script on `dev` and release it; each installation then rebuilds
([maintenance](docs/MAINTENANCE.md#windows-audio-plugins-reaper)).

Commit the refreshed pins on `dev`. Once CI passes and `dev` is released, the
next `./bin/shaffy update` on each machine installs the new Yaru icons, the new
collections and the plugins of the new lock ([Updating](docs/UPDATING.md)).

Retirements and migrations carry a `Remove after YYYY-MM-DD` comment
([AGENTS.md](AGENTS.md#retirements-and-migrations)). Delete each one that
`outdated` lists on `dev`, with everything it names, and release it like a pin
refresh.

## Upstream workarounds

### The folder chooser

Until Niri includes [fix d054395](https://github.com/niri-wm/niri/commit/d054395)
for [issue 4691](https://github.com/niri-wm/niri/issues/4691), Nautilus 51.1
crashes when an XWayland application asks for a folder. Shaffy OS therefore
chooses files and folders with GTK's chooser:
`home/dot_config/xdg-desktop-portal/niri-portals.conf` is Niri's own portal
preferences plus one `FileChooser=gtk` line. After a Niri update:

1. Check that the running Niri (`niri msg version`, after logging in again)
   includes d054395; a higher version number alone does not prove it.
2. Remove the `FileChooser` line from that file, apply the home with
   `--checkout` from the `dev` worktree, and restart the portal with
   `systemctl --user restart xdg-desktop-portal.service`.
3. Choose a folder from an XWayland application, for example a local project in
   Codex. Nautilus's chooser should open and return the folder, and
   `journalctl --user --since '5 minutes ago'` should show no Nautilus crash and
   no `Delegated FileChooser call failed`. If it fails, restore the line.

When the line is gone and Niri's preferences equal the file, delete the file and
retire it in `home/.chezmoiremove`. A test compares the file with the installed
`/usr/share/xdg-desktop-portal/niri-portals.conf`, so a Niri update that changes
its preferences shows up there.
