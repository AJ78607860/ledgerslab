# Durable worker

GitHub Actions runs each agent stage as a job that is cut off after 55
minutes, and wakes only on events, a best-effort hourly schedule and bounded
requeues. The durable worker is a long-lived process that runs autonomous
tasks continuously instead:

```
LEDGERSLAB_EXECUTOR=worker python -m runtime worker
```

Code: [`runtime/worker.py`](../runtime/worker.py). Tests: `tests/test_worker.py`.

## What it does

Every `--poll` seconds (default 300) it:

1. checks that it is still running `main`'s current head;
2. discovers eligible tasks with the same rules as the workflow (labels,
   trusted authors, holds, dependencies, the stop label, the on/off switch);
3. sizes the team with the same workforce plan and weekly budget;
4. starts each new task as its own process, `python -m runtime run --issue N`,
   the very path the workflow's work job runs, and never two for one task.

Every 5 seconds it collects finished tasks (and their reports) and enforces
each task's time limit (`--task-timeout`, default 240 minutes, up to 24 hours):
a task over its limit is asked to stop, then killed after a grace period.
Stopping signals the task's whole process group and removes any isolated test
container it left. On SIGTERM the worker launches nothing new and gives
running tasks up to 15 minutes to finish before stopping them the same way;
whatever stage is cut off resumes from the signed journal next time. It
writes `heartbeat.json` in its state directory on every pass, and one JSON line
per event to standard output.

## Why it survives restarts

Nothing durable lives in the worker. Each task's state is its signed journal
on GitHub. If the worker, its machine or a task process dies, the next pass
reads the journal and resumes: a finished stage is never redone, the stage in
flight is retried within its attempt bound, and a failed build attempt's saved
work comes back from its checkpoint (see "Checkpoints within a stage" in
[autonomous.md](autonomous.md)).

## Safety: the workflow's rules, kept

| Rule | How the worker keeps it |
|---|---|
| Only code a human merged to `main` spends money | The worker's checkout must be clean and exactly `main`'s current head. Every task process checks again before any paid call. When `main` moves, nothing new starts; running tasks finish; then the worker updates itself to the new head and restarts (or, with `--no-update`, exits for its host to redeploy). |
| Agent code never runs beside the keys | The worker refuses to start without Docker and an immutable test image (`LEDGERSLAB_TEST_IMAGE`, `sha256:…`). Tests run in a container with no network, read-only, as a non-root user. |
| One executor per task | The worker runs only with `LEDGERSLAB_EXECUTOR=worker` on its host. The workflow stands down only when the repository variable `LEDGERSLAB_EXECUTOR` is `worker`. Set both together. |
| Controls | The on/off switch, `LEDGERSLAB_STOP`, the `team:stop` label, the control issue, budgets, trusted authors, three-vendor reviews, the red team and the human merge to `main` all apply unchanged. |

## Host

The host needs Docker, Python 3.12 or later, git and outbound HTTPS to GitHub
and the model provider. Hosting platforms without Docker (for example a plain
Render web service or cron job) are **not** suitable: without an isolated test
container, agent-written tests would run beside the keys. A small VM with
Docker is enough.

1. Clone `main` and install: `pip install -r requirements.txt`.
2. Build the test image the workflow builds, and set `LEDGERSLAB_TEST_IMAGE`
   to its ID (`docker image inspect --format '{{.Id}}' <name>`).
3. Give the worker the same variables and secrets as the workflow's work job
   (see `.github/workflows/ledgerslab.yml`), plus `LEDGERSLAB_EXECUTOR=worker`.
   Keep the secrets in the host's secret store, readable only by the worker's
   user.
4. Run it under a supervisor that restarts it, for example systemd:

```
[Service]
WorkingDirectory=/opt/ledgerslab
EnvironmentFile=/etc/ledgerslab/worker.env
ExecStart=/usr/bin/python3 -m runtime worker --state-dir /var/lib/ledgerslab-worker
Restart=always
RestartSec=60
KillSignal=SIGTERM
# At least the drain (900 s) plus the grace (60 s): systemd must not kill the
# worker while running tasks finish.
TimeoutStopSec=1020
```

5. Set the repository variable `LEDGERSLAB_EXECUTOR` to `worker` so the
   workflow stands down, and give the pilot App **Variables: read**. The worker
   reads that variable and refuses to start unless it says `worker`, so the
   workflow and the worker never run the same tasks. One worker per host and
   state directory (a lock file enforces it); run only one host. To hand execution back, clear the variable and stop
   the worker.

## Options

| Option | Default | Range |
|---|---|---|
| `--state-dir` | `~/.ledgerslab-worker` (or `LEDGERSLAB_WORKER_STATE`) | |
| `--poll` | 300 seconds | 30–3600 |
| `--task-timeout` | 240 minutes | 10–1440 |
| `--max-steps` | 40 | 1–40 |
| `--ci-timeout` | 900 seconds | 1–1200 |
| `--no-update` | off | exit when `main` moves instead of updating |
| `--once` | off | one pass, then wait for its tasks |

## Limits

- One worker at a time. Two workers would each refuse a task the other holds
  (the per-task ledger lock is per machine), but they could start the same
  task twice across machines: run one.
- If the worker dies while the repository variable says `worker`, nothing
  runs. The [watchdog](watchdog.md) reports ready tasks that nobody picks up.
- The `missions` workflow (connected repositories) still runs on GitHub
  Actions.
