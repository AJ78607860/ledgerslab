# Watchdog and alerts

On 13 December 2026 GitHub Actions was locked for a billing problem. Every
Ledger's Lab run failed before it started, and nothing reached a person for
days. The watchdog makes sure that cannot happen silently again. It reads
GitHub (read-only) and posts alerts to Slack, outside GitHub.

```
python -m runtime watchdog --repo AJ78607860/ledgerslab            # check and alert
python -m runtime watchdog --repo AJ78607860/ledgerslab --dry-run  # print only
```

Code: [`runtime/watchdog.py`](../runtime/watchdog.py). Tests: `tests/test_watchdog.py`.

## What it alerts on

| Alert | Severity | When |
|---|---|---|
| `actions-failing` | critical | Two or more `ledgerslab` runs in a row have failed (skipped and cancelled runs are ignored) |
| `run-stuck` | critical | Any workflow run queued, waiting, pending or in progress for more than 75 minutes (agent jobs time out at 55) |
| `watchdog-config` | warning | Once a day while trusted author ids or the token are missing: without them the task rules cannot tell queued from idle, so they are not guessed |
| `watchdog-error` | critical | The watchdog could not read GitHub |
| `queue-empty` | warning | No eligible agent task (`agent-task` + `ready`, trusted author, not held, no open `depends on`) for 6 hours: the agents are idle |
| `not-picked-up` | warning | An eligible task untouched for 3 hours: sweeps are not reaching it |
| `needs-human` | decision | An open issue labelled `needs-human` |
| `daily` | ok | At 08:00 UTC, only when nothing at all is wrong (not merely nothing due), a one-line all-clear. If it stops arriving, the watchdog itself has stopped |

### Investigation: every failure says why and what to do

For `actions-failing` the watchdog reads the messages the newest failed run's
failed jobs left (their check-run annotations, read-only) and matches them
against known causes. The alert then says what went wrong and what a person
should do, for example:

> 6 `ledgerslab` runs in a row have failed (last success 4.6 h ago). Why:
> Branch protection on `main` no longer requires the `tests` check, so the
> agents refuse to start (a safe stop: no model spend). What to do: in GitHub,
> Settings → Rules → the `main` ruleset, add the required status check `tests`.

Known causes: lost branch protection, GitHub billing, the weekly AI budget,
the kill switch, the AI provider refusing or limiting calls, and job time-outs.
An unknown cause is quoted, never guessed. Add a cause in `CAUSES` in
`runtime/watchdog.py`, with a test, when a new one turns up.

A missed hourly schedule alone is not alerted, because GitHub's schedule is
best effort; a ready task that nobody picks up is.

## How often, and repeats

The watchdog keeps no state, so it runs on hosts without a disk. Each rule
knows since when its condition has held (a failing streak: since the run that
made it a streak). An alert is sent in the one interval window after that,
then again every 12 hours while it lasts (decisions every 24 hours). Set
`LEDGERSLAB_WATCHDOG_INTERVAL_MIN` to the schedule's interval (default 15; an
invalid value falls back to 15) so each alert is sent once per window.

Accepted limit of having no state: if a watchdog run is skipped or more than
one interval late, that window's alert is missed until the next repeat
(12 hours) or, for anything still wrong, the daily message stays silent,
which itself says something is wrong. Messages are Slack-escaped, so an issue
title cannot ping a channel or disguise a link. `watchdog-error` (GitHub
unreadable) is sent at most hourly.

## Where to run it

Run it **outside GitHub Actions**, or a locked Actions account silences it
too. The recommended host is a Render cron job:

| Setting | Value |
|---|---|
| Build command | `pip install -r requirements.txt` |
| Command | `python -m runtime watchdog --repo AJ78607860/ledgerslab` |
| Schedule | `*/15 * * * *` |

## Configuration

| Name | Kind | Purpose |
|---|---|---|
| `LEDGERSLAB_ALERT_WEBHOOK` | secret | Slack incoming-webhook URL (https only). Without it every run exits 1 (with or without alerts), so the cron job shows as failed until it is set |
| `LEDGERSLAB_WATCHDOG_TOKEN` | secret | Fine-grained, read-only GitHub token for this repository: Actions read, Checks read (for the failed jobs' messages), Issues read, Metadata read. Falls back to `LEDGERSLAB_TOWER_TOKEN` |
| `LEDGERSLAB_WATCHDOG_TRUSTED_IDS` | setting | Trusted author ids, as for autonomous runs. Falls back to `LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS` |
| `LEDGERSLAB_WATCHDOG_INTERVAL_MIN` | setting | Minutes between runs (default 15) |
| `LEDGERSLAB_WATCHDOG_REPO` | setting | Repository to watch (default `AJ78607860/ledgerslab`) |

## Limits

- It never writes to GitHub, changes controls or spends model budget.
- The webhook URL is a credential: it is never printed, even when delivery fails.
- "Queue empty since" is the time the last agent task closed, an approximation.
- Issues with `depends on #N` are not counted as eligible, whether or not #N is closed.
