# Long-running agents, part 1: how it works today

This page describes what the code does now. It proposes nothing. Each statement
names the file it comes from; where a file was not the source of a limit, the
page says so. Part 2 (what could change) is separate work.

## 1. Executors

Two executors run the same task path, `python -m runtime run --issue N`
(`docs/worker.md`).

**GitHub Actions jobs** (`.github/workflows/ledgerslab.yml`, described in
`docs/worker.md`):

- Each agent stage is a job cut off after 55 minutes (`docs/worker.md`).
- Jobs wake only on events, a best-effort hourly schedule and bounded requeues
  (`docs/worker.md`).
- They need no machine of our own.
- The workflow stands down only when the repository variable
  `LEDGERSLAB_EXECUTOR` is `worker` (`docs/worker.md`).

**The durable worker** (`runtime/worker.py`, `docs/worker.md`):

- It is a long-lived process that polls every `--poll` seconds (default 300) and
  starts each eligible task as its own process, never two for one task
  (`docs/worker.md`).
- Each task has its own time limit, `--task-timeout`: default 240 minutes, up
  to 24 hours (`docs/worker.md`).
- It writes `heartbeat.json` on every pass (`docs/worker.md`).
- On SIGTERM it starts nothing new and gives running tasks up to 15 minutes
  (`docs/worker.md`).
- It needs Docker, an immutable test image, and one host. If it dies while the
  variable says `worker`, nothing runs (`docs/worker.md`).
- The `missions` workflow still runs on GitHub Actions (`docs/worker.md`).

## 2. State that survives

Nothing durable lives in the worker. A task's state is its signed journal on
GitHub (`docs/worker.md`). The records are wrapped in an `ll-pilot-v1` envelope
with an HMAC (`runtime/handover.py`: `ENVELOPE`, `hmac`).

The journal tracks four stages in order: build, review, red team and final
check (`runtime/handover.py`: `STAGES`). After a crash or restart the next pass
reads the journal and resumes: a finished stage is never redone, and the stage
in flight is retried within its attempt bound, `MAX_ATTEMPTS = 3`
(`docs/worker.md`, `runtime/handover.py`). Resuming rather than redoing means
no signed stage is paid for twice.

A task's journal survives a budget change, because the budget line is set aside
when the journal is identified (`runtime/handover.py`: `task_scope`).

## 3. Within a stage

- **Step limit.** The agent has a fixed number of turns and is told how many
  remain (`runtime/agent.py`: `PROTOCOL`). The worker's `--max-steps` defaults
  to 40 and cannot exceed 40 (`docs/worker.md`).
- **Free retries.** Empty, cut-off or malformed replies are retried without
  using a step, at most `MAX_FREE_RETRIES = 6` times; every call is still
  charged (`runtime/agent.py`).
- **Context budget.** The newest two results are always shown in full. Older
  ones stay in full only while the total is within `CONTEXT_BUDGET = 48_000`
  characters; the rest are cut to 300 characters. A read of a file that was
  written afterwards is marked stale (`runtime/agent.py`: `_render`,
  `_full_results`, `_stale_reads`).
- **Working notes.** The model may attach a `note` to any action. At most 12
  notes of 400 characters are kept, newest first to survive, and they are shown
  after every result (`runtime/agent.py`: `MAX_NOTES`, `MAX_NOTE`).
- **Checkpoints.** If a build attempt runs out of steps or finishes with failing
  tests, its unfinished work is saved on a separate branch, `checkpoint/issue-N`,
  and signed into the journal with its base and the builder's notes
  (`docs/autonomous.md`, "Checkpoints within a stage"; the code is in
  `runtime/live_pilot.py`). The same vendor's next attempt in the same round on
  the same base gets the work back, uncommitted. It is never given to another
  vendor and is still tested and reviewed like any other change
  (`docs/autonomous.md`).

## 4. Between rounds

A rejected change goes back to its builder with the reviewer's findings and is
reviewed again from scratch, for at most `MAX_ROUNDS = 3` rounds
(`runtime/handover.py`).

The builder's working notes are signed into its "passed" record (at most 12
notes of 400 characters) and handed to the builder of the next round only
(`runtime/handover.py`: `MAX_HANDOVER_NOTES`, `handover_notes`). Reviewers never
see them, so each review stays independent of the builder's own reasoning
(`runtime/handover.py`, comment above `MAX_HANDOVER_NOTES`).

When all rounds are used, the runtime may recruit one fresh builder of a
different vendor for 2 more rounds, then a human decides (`runtime/handover.py`:
`MAX_RECRUITS`, `RECRUIT_ROUNDS`).

## 5. When a model or provider fails

- **Provider retries.** Statuses 429, 503 and 529 are retried after about 2 and
  8 seconds, with jitter, so at most three attempts. A connection that never
  opened (refused, or the name did not resolve) is also retried. Timeouts and
  500, 502, 504 and 408 are not, because the model may already have run and been
  billed (`runtime/providers.py`: `RETRYABLE`, `RETRY_DELAYS`, `_post`).
- **A model that is not working.** One run stops after 4 empty replies in a row
  (the check is on `MAX_SILENT_REPLIES`), 6 empty replies in total or 10
  unreadable ones, and says so in a signed failure reason
  (`runtime/policy.py`: `MAX_EMPTY_IN_A_ROW`, `MAX_EMPTY_REPLIES`,
  `MAX_UNREADABLE_REPLIES`, `broken_model`; used in `runtime/agent.py`).
- **Budget shares.** Each later stage keeps back 10% of the task budget while an
  earlier stage runs, so a costly build cannot starve the reviews
  (`runtime/policy.py`: `STAGE_RESERVE`).
- **Build failover.** A builder that cannot finish within its attempts is
  replaced by a different vendor that has not failed this task, at most
  `MAX_FAILOVERS = 2` times per task. A model that stopped as broken gets
  `BUILD_BROKEN_ATTEMPTS = 1` attempt before failover (`runtime/handover.py`,
  `runtime/policy.py`).
- **Review-stage reassignment.** A review, red-team or final-check vendor that
  used every attempt without a signed result is replaced once per stage per
  round (`MAX_REASSIGNS = 1`) by another vendor still independent of the change.
  The failed vendor never takes that stage back. After one broken-model failure
  (`STAGE_BROKEN_ATTEMPTS = 1`) it is not paid again for the same head
  (`runtime/handover.py`, `runtime/policy.py`).
- **When the limits run out,** a human decides, with the real reasons
  (`runtime/handover.py`).

## What this page does not claim

It does not describe any mechanism beyond those above. In particular, it makes
no claim that a task can outlive its journal, or that notes reach reviewers.
