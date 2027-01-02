# Home backup

`restic-home` backs up the whole home to one restic repository over SFTP, verifies
every new snapshot and keeps retention to this home's own snapshots. Restic is
installed by the `home_backup` role (`./bin/shaffy apply --system --tags
home_backup`); everything else belongs to the home.

## Settings

The supplement's `backup` settings name the repository and how this home's
snapshots are recognised:

```yaml
backup:
  host: laptop                 # snapshot hostname
  tags: [automatic, shaffy]    # every new snapshot carries all of them
  repository:
    id: "<64 hex digits>"      # from restic-home inspect or init
    sftp: {host: nas.example, port: 2222, user: restic-laptop, path: repository,
           host_key: "ssh-ed25519 AAAA..."}
  time: "01:15"                # start of the daily backup; the default
  excludes: ["~/Projects/some-database/data"]    # beside the public caches
  retention: {daily: 14, weekly: 8, monthly: 12} # the defaults
```

Host, home path and tags together select this home's snapshots, for listing,
verification and retention alike; keep them when reinstalling, so the new
installation continues the old series. The home apply renders
`~/.config/restic-home/{backup.json,ssh_config,known_hosts,excludes}` from them;
without `backup` settings nothing of the client is rendered. SSH accepts only the
pinned host key. The repository password and SSH key are never in either
repository: they are `~/.config/restic-home/password` and `id_ed25519` (0600),
created or restored by hand.

## Lifecycle

- **Create.** With the settings but no `repository.id` yet, `restic-home init`
  creates a new repository at the endpoint (it refuses one that exists) and
  prints its ID. Put the ID into `backup.repository.id` and apply the home.
- **Adopt.** For an existing repository, `restic-home inspect` prints its ID,
  whether it matches the settings, and every snapshot in it, so the ID and the
  host and tags of the series to continue can go into the settings. Every other
  mode refuses a repository whose ID differs from the settings.
- **Verify.** `restic-home backup` makes a snapshot and verifies it from its exact
  ID before it writes the receipt,
  `~/.local/state/shaffy/home-backup/last-success.json`. A marker written just
  before the backup must come back identical, proving the snapshot holds this
  run; then up to three random files that did not change during the run are
  restored and compared with the home. Samples come from outside hidden
  directories, where keys and credentials live, because the receipt records their
  SHA-256. `restic-home verify` repeats the comparison against the receipt later.
  The weekly maintenance runs `restic check`; the monthly check reads all data.
- **Activate.** The `backup` integration (`integrations: {backup: managed}`) links
  the three timers into `timers.target.wants`. Until the receipt in
  `~/.local/state/shaffy/home-backup/` records a verified backup of the
  configured repository, an apply leaves the timers out and `./bin/shaffy status`
  says that the integration waits, so the schedule never starts on an untested
  configuration. A machine whose timers are already enabled records them with
  `./bin/shaffy integration backup adopt`.
- **Disable.** `backup: disabled` removes exactly those three links; the
  configuration, credentials, repository and receipt stay. Running services stop
  at the next logout or with `systemctl --user stop`.

## Behaviour

Each run backs up the home with `--one-file-system` and `--exclude-caches`.
The public exclusions are regenerable caches, the Trash and Docker's data; the
settings add personal ones. Routine backup never prunes. Maintenance plans the
retention first, refuses a plan with any snapshot outside this home's host, path
and tags, then removes exactly the planned snapshots, prunes and checks. The last
verified snapshot always stays. A run that was incomplete, failed its
verification or was killed can leave a snapshot too. Maintenance tags those
`unverified`, which gives them the same retention apart, so they never take the
place of a verified snapshot of the same day, week or month. The tag gives a
snapshot a new ID. Without a receipt for this repository whose snapshot is still
there, maintenance removes nothing; a successful `restic-home backup` lets it
continue.

Only the home is backed up, and not all of it. Rootless Docker keeps its images
and volumes in `~/.local/share/docker`, which is left out: many of those files
belong to the containers' users, restic cannot read them, and a backup that cannot
read a file does not complete cleanly. Export databases into the rest of the home
with each database's own dump tool, and repeat the export after changes worth
keeping.

### When a backup stops

`./bin/shaffy status` shows when the last backup was verified. While later runs
are not, it also shows when the last one began, why it failed, and the age of the
newest incomplete snapshot. It says `OVERDUE` once no run has been verified for
three days, counted from the first run that was not. After a laptop was off for
two weeks, `status` therefore shows a backup of 14 days ago without that word; the
timer catches up within minutes of the login. restic-home keeps this in
`~/.local/state/shaffy/home-backup/unverified.json`.

One file or folder that restic cannot read, often one that root created in the
home, makes a run incomplete. Its snapshot is kept and holds everything else, but
it does not count as verified. The run ends with exit status 3, which the service
does not retry, because the file stays unreadable until you act. `status` and
the service's journal name the path. Then do one of these, and run
`restic-home backup`:

- Take the path back with `sudo chown -R "$USER": PATH`, or remove it, if nothing
  needs it as root's.
- Add it to `backup.excludes` in the supplement and run `./bin/shaffy apply
  --home`.

Other failures, such as a server that is away, are retried every half hour, up to
four runs in six hours, and again by the next night's timer.

Private backup progress and errors are in `~/.cache/restic-home/backup.jsonl` and
`backup.stderr`. The user services serialize operations with a local lock and the
[repository's locks](#locks-in-the-repository), and run with the home read-only and only
`~/.cache/restic-home` and `~/.local/state/shaffy/home-backup` writable.

A maintenance or a check that fails is not retried before its next turn, a week or
a month later. Until one succeeds, `status` says since when none has, why the last
one failed and which command to run. restic-home keeps this in
`maintenance.json` and `check.json` beside the receipt.

### Locks in the repository

Every restic run leaves a lock in the repository while it works. The maintenance
and the check need the repository to themselves, so any other lock stops them. A
backup only waits for the lock of a maintenance or a check. A run that loses its
connection cannot remove its own lock. So before each backup, maintenance and
check, and only after the repository's ID matched the settings, restic-home runs
`restic unlock`, which removes stale locks and no others. restic 0.20
([`lock_file.go`](https://github.com/restic/restic/blob/v0.20.0/internal/repository/lock_file.go))
takes a lock for stale in two cases:

- It was last renewed more than 30 minutes ago, whichever machine made it.
- This machine made it, and its process is gone.

A run that is alive renews its lock every five minutes. One that could not for
more than 20 minutes, for example because its laptop was asleep, looks for its
lock first and stops when it is gone. So another machine's backup that still
runs keeps its lock, and the maintenance fails and says so. This holds under
three conditions, which restic itself sets:

- Every machine that uses the repository has a host name of its own.
- The clocks of those machines are right.
- On this machine, only your own account runs restic on the repository. restic
  cannot see that another account's process is alive.

A lock that restic cannot read stays, and the work that it stops fails. Once no
machine is using the repository, remove it by hand with `restic unlock
--remove-all`, which restic-home never runs.

## Schedule and manual commands

- Daily backup: 01:15, or the supplement's `backup.time`, with up to ten minutes
  of random delay.
- Weekly maintenance: Saturday 04:30, with up to twenty minutes of random delay.
- Monthly full repository-data check: first day of the month at 05:30, with up
  to thirty minutes of random delay.

These are user timers with `Persistent=true`; they run while the user manager is
active and catch up missed runs when started. They do not wake a powered-off
laptop, and without linger they wait for a login.

Choose a `backup.time` at which the server stays up for as long as a backup takes.
A server that installs its updates and restarts in the same hour breaks the
connection, and the backup has to start again.

`restic-home status` shows the last receipt, `restic-home snapshots` this home's
snapshots and `restic-home retention-plan` what maintenance would remove. Start a
background backup with `systemctl --user start --no-block
restic-home-backup.service`. `restic-home dry-run` scans without creating a
snapshot; `restic-home check` reads and verifies all repository data.

## Validation

The tests create a temporary repository with a snapshot of another host, back up
a synthetic home, and check that verification restores the marker and random
unchanged files but never hidden or excluded ones, that a file changed after the
backup is not sampled, that maintenance removes only what the policy drops from
this home's snapshots, that each of its guards stops it before anything is
removed, that the last verified snapshot survives twenty days of incomplete runs
with the weekly maintenance in between, that no failed run costs an older
verified snapshot its place, that
corrupted samples, an unpinned or different repository and settings rendered for
another home are refused, and that without a receipt there is no verified backup.
They also check that the lock of a run that died stops no backup, maintenance or
check, that the lock of a live run still stops the last two, and that no lock is
removed from a repository the settings do not name.

References: [Restic backup behaviour](https://restic.readthedocs.io/en/stable/040_backup.html),
[repository checks](https://restic.readthedocs.io/en/stable/045_working_with_repos.html),
and [restore operations](https://restic.readthedocs.io/en/stable/050_restore.html).
