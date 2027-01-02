"""What `./bin/shaffy status` says about the home backup, from the records restic-home keeps.

restic-home (home/private_dot_local/bin/executable_restic-home) writes `last-success.json` for each
verified backup and, until a run is verified, `unverified.json`: since when runs have not been
verified, why the last one was not, and the newest incomplete snapshot. `maintenance.json` and
`check.json` say the same of the weekly maintenance and the monthly check, until one succeeds.
Nothing here reaches the repository or the user manager.
"""

from datetime import UTC, datetime, timedelta
import json

from .pins import printable

# Runs that fail for this long are a backup that stopped, not a night without the network.
OVERDUE = timedelta(days=3)
JOURNAL = 'journalctl --user -u restic-home-backup.service'


def _read(path, *times):
    """The record at PATH with TIMES parsed, or None when it is missing or damaged."""
    try:
        record = json.loads(path.read_text())
        return record | {name: datetime.fromisoformat(record[name]).astimezone() for name in times}
    except OSError, ValueError, KeyError, TypeError:
        return None


def _ago(moment, now):
    days = (now - moment) // timedelta(days=1)
    if days < 0:
        return f'{moment:%Y-%m-%d %H:%M}, in the future: check the clock'
    return f'{moment:%Y-%m-%d %H:%M}, ' + ('less than a day ago' if days == 0 else f'{days} day{"s" * (days != 1)} ago')


def _upkeep(directory, now):
    """A line for the maintenance and the check when their last run failed or has not finished."""
    for mode in ('maintenance', 'check'):
        record = _read(directory / f'{mode}.json', 'since', 'started_at')
        if not record:
            continue
        since = f'  No {mode} has succeeded since {_ago(record["since"], now)}'
        if record.get('error'):
            yield (
                f'{since}: {record["error"]}. See journalctl --user -u restic-home-{mode}.service, '
                f'then run restic-home {mode}.'
            )
        else:
            yield f'{since}; the last run began {_ago(record["started_at"], now)}, and has not finished.'


def report(directory, scheduled, now=None):
    """The lines on the backup whose records are in DIRECTORY; SCHEDULED when its timers are managed."""
    now = now or datetime.now(UTC)
    lines = _runs(directory, scheduled, now)
    return [printable(line) for line in [*lines, *_upkeep(directory, now)]] if lines else []


def _runs(directory, scheduled, now):
    """The lines on the backups themselves.

    Age alone is no alarm, because a machine that was off has an old backup too. Runs that keep
    failing are, and so is an incomplete one, which stays so until somebody acts.
    """
    receipt = _read(directory / 'last-success.json', 'completed_at')
    unverified = _read(directory / 'unverified.json', 'since', 'started_at')
    if unverified and receipt and unverified.get('after') != receipt.get('snapshot_id'):
        unverified = None  # a later run was verified
    if not (scheduled or receipt or unverified):
        return []
    verified = f'last verified {_ago(receipt["completed_at"], now)}' if receipt else 'no verified backup on record'
    if not unverified:
        lines = [f'Home backup: {verified}']
        if scheduled and not receipt:
            lines.append('  Run restic-home backup.')
        elif scheduled and now - receipt['completed_at'] >= OVERDUE:
            lines.append(
                '  No later run is on record. After this machine was off or asleep, the timer catches up within '
                'minutes of a login. If this line stays, look at systemctl --user list-timers '
                f'restic-home-backup.timer and {JOURNAL}.'
            )
        return lines
    overdue = now - unverified['since'] >= OVERDUE
    lines = [f'Home backup: {"OVERDUE, " if overdue else ""}{verified}']
    if overdue:
        lines.append(f'  No run since {unverified["since"]:%Y-%m-%d %H:%M} could be verified.')
    error = unverified.get('error')
    lines.append(
        f'  The last run began {_ago(unverified["started_at"], now)}, '
        + (f'and failed: {error}' if error else 'and has not finished.')
    )
    incomplete = unverified.get('incomplete')
    if incomplete:
        completed = datetime.fromisoformat(incomplete['completed_at']).astimezone()
        first = f', the first {incomplete["unreadable"][0]}' if incomplete['unreadable'] else ''
        lines.append(
            f'  The newest incomplete snapshot is {incomplete["snapshot_id"][:8]} ({_ago(completed, now)}). It holds '
            f'everything but the {incomplete["unreadable_count"]} path(s) that restic could not read{first}.'
        )
    if error and 'incomplete' not in error:
        lines.append(f'  See {JOURNAL}, then run restic-home backup.')
    return lines
