# Long-running agents: how it works today

Part 1 of #129 (issue #153). This page describes current behaviour only, from
the code. Each statement names the file it comes from. Future design is not
covered here.

## 1. Executors

**GitHub Actions jobs** (`.github/workflows/ledgerslab.yml`):

- Each agent stage runs as a job that is cut off after 55 minutes
  (`timeout-minutes: 55`).
- Jobs wake on events and on an hourly schedule (`cron: "17 * * * *"`), which
  GitHub runs on a best-effort basis. Bounded requeues retry work that did not
  finish.
- Concurrency groups stop two jobs working the same task at once.
- A job cannot run past 55 minutes, and cannot run continuously.

**The durable worker** (`runtime/worker.py`, documented in `docs/worker.md`):

- It is a long-lived process: `LEDGERSLAB_EXECUTOR=worker python -m runtime worker`.
- Every `--poll` seconds (default 300) it checks that it still runs `main`'s
  current head. It then discovers eligible tasks with the same rules as the
  workflow, and starts each task as its own `python -m runtime run --issue N`
  process, never two for one task.
- Each task has a time limit (`--task-timeout`, default 240 minutes, up to 24
  hours). A task over its limit is asked to stop, then killed after a grace
  period.
- On SIGTERM it starts nothing new and gives running tasks up to 15 minutes.
- It runs the same code path as the workflow's work job. It adds time, not
  new permissions.

## 2. State that survives

- **The signed journal** (`runtime/handover.py`). Every stage event (start,
  pass, fail, failover, reassignment) is an issue comment that carries an
  `ll-pilot-v1` envelope.
  - Each envelope is signed with HMAC-SHA256 over the payload
    (`Journal`, `hmac.new(self.secret, b"ledgerslab-pilot-v1\0" + payload, ...)`).
  - Only comments from trusted authors, with a valid signature, are read back.
- **Why a restart resumes.** `Handover` rebuilds the task's stage, round,
  attempts, failovers and reassignments from those records
  (`runtime/handover.py`).
  - A new job or worker process therefore continues at the recorded stage.
  - Work that is already signed is not redone, and attempts already counted
    stay counted (`MAX_ATTEMPTS = 3` per stage).
- **Spend.** Each record carries its cost (`usd`) and an `econ` block of
  calls, tokens, exact models, steps and unreadable replies
  (`stage_numbers` in `runtime/live_pilot.py`). Budgets are therefore checked
  against signed spend, not against memory.

## 3. Within a stage

- **The step limit** (`runtime/agent.py`). An agent run has a step budget.
  - The agent's own default is 30 (`max_steps: int = 30`).
  - The autonomous `run` and `worker` commands pass 40 (`runtime/__main__.py`).
  - Unreadable replies are retried without using a step, up to
    `MAX_FREE_RETRIES = 6`.
- **The context budget** (`runtime/agent.py`).
  - The newest `KEEP_FULL_RESULTS = 2` results are always shown in full.
  - Further results are kept in full up to `CONTEXT_BUDGET = 48_000`
    characters, newest first.
  - Older results are shortened to `ELIDED = 300` characters, and a read of a
    file that was written later is marked stale.
- **Working notes** (`runtime/agent.py`). A model can attach a `note` to any
  action. The newest `MAX_NOTES = 12` are kept and shown after the latest
  result, so they survive the shortening above.
- **Checkpoints of failed build attempts** (`runtime/live_pilot.py`; see
  "Checkpoints within a stage" in `docs/autonomous.md`).
  - If a build attempt runs out of steps or finishes with failing tests, its
    unfinished work is saved on `checkpoint/issue-N`, never the task branch.
    That commit, its base and the builder's notes are signed into the journal.
  - The same vendor's next attempt in the same round starts with that work.
  - A checkpoint is never handed to another vendor.

## 4. Between rounds

- When a reviewer rejects a change, it goes back to its builder with the
  findings, for at most `MAX_ROUNDS = 3` rounds (`runtime/handover.py`).
- The builder's working notes are signed into its "passed" record
  (`handover_notes`, at most 12 notes of 400 characters each), and are handed
  to the builder of the next round only (`runtime/handover.py`,
  `runtime/live_pilot.py`).
- **Reviewers never see those notes.** Reviewers must judge the change as it
  stands, independently of the builder's own account of it
  (`runtime/handover.py`: "never to reviewers, who stay independent").
- After the rounds are used up, one fresh builder can be recruited from the
  reviewers who found the defects, for `RECRUIT_ROUNDS = 2` more rounds
  (`MAX_RECRUITS = 1`, `runtime/handover.py`).

## 5. When a model or provider fails

- **Retries** (`runtime/providers.py`). HTTP 429, 503 and 529 (`RETRYABLE`),
  and requests that never reached the provider, are retried twice. The waits
  are `RETRY_DELAYS = (2.0, 8.0)` seconds plus jitter.
- **Policy limits** (`runtime/policy.py`). Within one agent run, the run stops
  so the work can move on if the model sends any of these:
  - `MAX_EMPTY_IN_A_ROW = 4` empty replies in a row;
  - `MAX_EMPTY_REPLIES = 6` empty replies in total;
  - `MAX_PROSE_IN_A_ROW = 3` prose-only replies in a row;
  - `MAX_UNREADABLE_REPLIES = 10` unreadable replies in total.

  A model stopped for this gets `BUILD_BROKEN_ATTEMPTS = 1` /
  `STAGE_BROKEN_ATTEMPTS = 1` attempt rather than three.
- **Build failover** (`runtime/handover.py`). A builder that cannot finish the
  build stage is replaced by a different vendor that has not failed this task.
  This happens at most `MAX_FAILOVERS = 2` times per task, and each failover
  is signed and checked against the budget.
- **Review-stage reassignment** (`runtime/handover.py`). A review, red-team
  or final-check stage that stalls is handed to another vendor that is still
  independent of the change, once per stage per round (`MAX_REASSIGNS = 1`).
  The vendor that could not finish never takes that stage back.
- **Then a person.** When none of these can continue, the task is paused with
  `needs-human` and a signed reason (`runtime/live_pilot.py`, `runtime/__main__.py`).
