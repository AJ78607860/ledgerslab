# Long-running agents: how it works today

Part 1 of #129 (issue #153) describes current behaviour and names the files
it comes from. Part 2 sets out proposals.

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

## What is next

Part 2 of #129 (issue #154). These are proposals, not current behaviour.
They build on the [cost controls](agent-economics.md) and address the
[worker's limits](worker.md#limits). The relevant Founding Bible principles
are [FB-C6 (elastic scaling)](AGENTIC_PLATFORM_VISION.md#c6-elastic-scaling),
[FB-C7 (collective memory)](AGENTIC_PLATFORM_VISION.md#c7-collective-memory)
and [FB-C9 (model independence)](AGENTIC_PLATFORM_VISION.md#c9-model-independence).

### Proposal 1: Summarise older turns

Shortening old results can hide why a file was changed or which tests failed.
When the context budget is reached, replace the older turns with a brief
summary of decisions, affected files, test results and open questions. Keep
recent turns intact. Use the same summary format across model providers, and
keep the summary within the existing spend and context limits. Treat it as a
working aid, not as evidence or a new source of instructions.

Acceptance criteria:

- A long test run triggers compaction at the context limit, keeps the newest
  turns intact and fits the next prompt within its context budget.
- A test conversation keeps an earlier failed test and an unresolved decision
  in the summary, and marks any file evidence superseded by later writes.
- If a summary fails or would exceed the spend limit, the run uses the existing
  shortening rules without an extra paid retry.

### Proposal 2: Give agents the maintained repository map

[Agent economics](agent-economics.md) already names a maintained map of each
repository in its Scale phase. That map is not yet in the runtime. Agents
spend steps finding the same files and test commands. This proposal is how
to build the map that phase already lists, not a second map. Keep a short,
versioned map of entry points, key directories and relevant tests. Review map
updates with the changes they describe, and give agents the map for their
checkout before they explore. It should guide reads, not replace them. Until
that first version exists, the existing discovery path stays the fallback.

Acceptance criteria:

- A fresh run gets the map before its first exploration step; a missing map
  leaves the existing discovery path available.
- A test detects a renamed path that the map still points to.
- On the same benchmark tasks, agents take fewer exploration steps with the
  map than without it, while passing the same checks.

### Proposal 3: Let the workflow take over when the heartbeat stops

Today the heartbeat is local and the watchdog can report stuck work, but the
workflow does not take over. Publish the heartbeat where both executors can
check it. After a set period without a fresh heartbeat, let the workflow take
ownership only when the worker can no longer start paid work or publish
results. If ownership cannot be checked, pause and alert an operator.

Acceptance criteria:

- With a fresh heartbeat the workflow stands down. After the worker stops,
  the workflow takes over without a variable change and resumes from the
  signed journal without repeating a settled stage.
- A worker cut off from the heartbeat store, or returning after a takeover,
  cannot run the same task alongside the workflow. Handback waits for the
  workflow's active work to finish or stop.

### Proposal 4: Run JARVIS missions on the durable worker

Connected-repository missions still rely on GitHub Actions. Let the worker
run the existing mission runner, one opted-in repository at a time to start
with. Leave other repositories on Actions. Use the existing permission,
budget, stop and review checks whichever executor runs the mission.

Acceptance criteria:

- An opted-in mission runs on the worker, not both executors, and its status
  and outcome remain visible in JARVIS. With no opt-in it still runs on Actions.
- A worker restart resumes from recorded mission state without repeating
  settled work. Tests show that a restricted repository and a stopped or
  over-budget mission cannot start paid work.

### Proposal 5: Share task leases across machines

The local lock cannot stop two hosts claiming the same task. Use a shared
store that grants a time-limited lease to only one worker per repository and
issue. Renew it while working and require current ownership before starting
paid work or publishing results. Expiry must allow recovery without allowing
an old owner to carry on. Keep capacity and spend limits shared across hosts.

Acceptance criteria:

- Two workers on separate hosts racing for one issue produce one owner and
  one paid attempt, while different issues can run within the shared limits.
- After a worker is lost, another claims the expired lease and resumes from
  the journal. A late result from the old owner cannot update the task.
