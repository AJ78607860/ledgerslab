# EAMAOL elastic layer

Status: built and tested offline (`runtime/elastic.py`, `runtime/elastic_run.py`, `runtime/elastic_cli.py`, their tests). It has not yet run a paid task, and real runs are off until `LEDGERSLAB_ELASTIC=on`. Issue #10.

Founding Bible principles this applies ([Founding Bible](AGENTIC_PLATFORM_VISION.md)):
[`FB-L1`](AGENTIC_PLATFORM_VISION.md#2-five-levels-of-ambition) (EAMAOL),
[`FB-C6`](AGENTIC_PLATFORM_VISION.md#c6-elastic-scaling) (elastic scaling),
[`FB-C4`](AGENTIC_PLATFORM_VISION.md#c4-adversarial-red-team-and-blue-team-verification) (build, review, red team and verify by different vendors),
[`FB-C9`](AGENTIC_PLATFORM_VISION.md#c9-model-independence) (model independence) and
[`FB-G`](AGENTIC_PLATFORM_VISION.md#10-human-governance) (human governance: budgets are AJ's, nothing merges to production without a person).

## What it does

One task becomes many sub-tasks, and as many agents work on it at once as its complexity calls for, within the runner's slots and the task's own budget.

1. **Plan (no model call).** `decompose` turns each listed item in the issue into a sub-task. Two items that name the same file are ordered, so their changes never race; "after item N" adds an explicit dependency. At most 64 sub-tasks per task.
2. **Size the team.** `size_team` takes the widest set of sub-tasks that can run together (the complexity), then bounds it by the runner's slots, the task budget and the weekly remainder. The task budget is the one the runtime already gives (`Budget: $N` line or the size estimate): a quarter is kept for the combined PR's review pipeline and the rest is split evenly across sub-tasks. **No budget is ever raised.**
3. **Queue with leases.** `ElasticQueue` keeps sub-tasks in the runtime's own SQLite store. Each claim is one lease with a fencing token and a time limit; workers renew it with heartbeats. An expired lease is taken over (its late result is refused) and the lost agent's allowance is counted as unknown spend at its worst case. An allowance must be a finite amount above zero, and unknown spend is settled at the amount stored with the lease. Retries are bounded (3), then the sub-task fails and a person decides.
4. **Independence, per sub-task.** Every sub-task goes build → review → red team → verify. The vendor that built it never checks it, a vendor never checks it twice, and a checker never rebuilds it. A rejection at any check sends it back to be rebuilt. The model decides the vendor: an agent whose stated vendor is not its model's is refused, different spellings of one company (`xai`, `x-ai`) count as one, and both the vendor and the model are compared with everyone who has already worked on the sub-task. A passing check must name the full commit it checked; without it the check does not count.
5. **Stop switches.** The existing scopes (`global`, `vendor:…`, `peer:…`) plus `elastic` (all elastic work) and `task:<key>` (one task) refuse new claims and end heartbeats. `cancel(task)` stops a task; what in-flight agents spent is still recorded.
6. **Merge-back.** When every sub-task is done, `merge_back` merges their branches in dependency order into one branch. A conflicting sub-task is sent back to be rebuilt on top. The combined branch then goes through the existing review, red team and Quadrahelm QA pipeline as one pull request, and staging/production merge rules are unchanged.
7. **Live in the Control Tower.** Each claim writes a `worker_runs` row (agent, function, provider, model, runner, heartbeat), which the Tower already reads, so 20–30 agents on one task show up as live agents. `python -m runtime elastic status` gives the same view with spend per agent; an unknown charge shows as unknown, never as zero.

## Where agents run

| Runner | How many at once | State |
| --- | --- | --- |
| GitHub Actions matrix | `.github/workflows/elastic.yml` spreads one task across up to `LEDGERSLAB_GHA_MAX_JOBS` jobs (default 20): sub-tasks joined by a dependency form one lane, and lanes are packed into the jobs, so nothing waits for a later run. `GithubMatrixRunner` itself remains an offline allocation helper. **Not deployed until AJ sets `LEDGERSLAB_ELASTIC=on`**; off, the workflow does nothing. | Wired, switched off |
| Worker pool (`WorkerPoolRunner`) | Up to `LEDGERSLAB_WORKER_POOL_MAX`; grows at once to the work available and shrinks by at most half a step, never below the workers holding leases. | Code and tests ready; needs AJ to provision |

Every worker runs `worker_loop`: claim, work while heartbeating, record, repeat. Because claims go through one database (`BEGIN IMMEDIATE` on the local SQLite file, or one advisory lock on a shared Postgres: see Many machines below), tens or thousands of workers can share it without two holding the same lease (tested with 30 real threads on one file and 1,000 simulated workers).

## Tested (zero paid calls)

`tests/test_elastic.py`: planning and dependencies, team sizing by complexity/runner/budget/weekly, budget split never raised, GitHub job cap and queueing, pool scaling 1 → 5 → 10 → 1, leases and fencing, expiry recovery, bounded retries, idempotent completion, independence (builder ≠ reviewer ≠ red team ≠ verifier), cancellation and every stop scope, budget exhaustion with unknown charges, Control Tower rows, 30 threads on one database, 1,000 workers over 20 tasks, merge-back with a real git repository and conflict requeue, and the `elastic` command.

`python -m runtime elastic simulate --workers 30 --subtasks 30` shows 30 agents working at once in a simulation.

## Issue #10 acceptance

| Criterion | State |
| --- | --- |
| Deterministic simulator tests: scaling 1 → 5 → 10 → 1 | Met (`test_worker_pool_is_off_until_configured_and_scales_down_gently`) |
| Dependency ordering | Met |
| Duplicate prevention | Met (one lease per sub-task, fencing, 30-thread test) |
| Budget exhaustion | Met (unknown charges at worst case) |
| Failed workers | Met (expired leases recovered, bounded retries) |
| Independent review | Met (per-sub-task vendor rules) |
| Stop switches | Met |
| One issue-to-reviewed-PR cycle in an authorised pilot | **Not yet**: needs the paid demo below |
| Compare with a single-agent baseline, record cost and accepted quality | **Not yet**: run alongside the demo |
| No claim of unlimited deployed capacity | Kept: capacity is whatever AJ provisions, and today GitHub's job limit |

**Scope of this PR (R2-F11).** This is the offline milestone of #10: the planner, the queue, the worker and merge-back, proven by tests and the simulator with no paid call. It does not complete #10. The two rows above stay "Not yet" until an authorised pilot produces a reviewed PR and a comparable single-agent run records its cost and accepted quality.

**Spending is capped before it happens (R2-F1).** A paid `worker_loop` refuses to start without the runtime's own `Budget`, which must have a weekly limit; only a worker marked `offline=True` (tests, the simulator) runs without one, and its paid calls are refused. The agent's model provider spends through `beat.budget`: before each request, that gate renews the lease, reads the stop switches and reserves the call's worst case against both what is left of the lease's allowance and the weekly limit. A call that doesn't fit is never sent. What is recorded is what the gate measured, not only what the agent says, and an unmeasured charge counts at the lease's whole allowance. `reserve` can add a further gate shared between machines. Overrun detection at completion stays as a second line. A stop on everything, one vendor or one agent pauses work: a result that arrives meanwhile is charged but not applied, and the sub-task goes on when the stop is lifted. Only cancelling the task ends it.

## Real agents (part 2: `runtime/elastic_run.py`, `runtime/elastic_cli.py`, `.github/workflows/elastic.yml`)

**Off until AJ sets `LEDGERSLAB_ELASTIC=on`.** With it unset every command except `stop` and `resume` refuses before any model call, and every job in `elastic.yml` is skipped.

- **The agent behind each claim.** `make_agent_fn` runs the existing agent (`runtime/agent.py`) for the claim's role (build, improve, red team, verify) in its own checkout: for a build, the staging base (or the commit a conflict is rebuilt from) with the verified commit of every sub-task it depends on merged in; for a check, the recorded commit itself (detached, not the branch's tip). The commit is read before and after a check; a check on any other commit does not count. The provider is wrapped so the lease is renewed and every stop switch is read before **each** model call; a stop or a lost lease ends the work before the next call and before any push. That includes a `team:stop` issue opened on GitHub after the work began, read afresh before every call; before a push the task itself is read again too, and nothing is pushed if it was held, closed or changed. If GitHub can't be read, the work stops. Each claim may spend at most its allowance (the sub-task's share over its four roles), checked before every call, which is also what a lost lease is counted at; a charge the provider does not report or measure is recorded as unknown, never as zero, and counts at the whole allowance. The administrator's per-task limit (the lower of the runtime budget's and the Tower's) covers the whole task, all its agents together: a lower limit lowers the budget that is split, and a run planned above it is refused. The red team's attack tests are taken out of its checkout and run twice on a second, unchanged checkout of the candidate, and that run decides, not the model; if it changed anything else, its result does not count. A reviewer or verifier that edits sends the part back to be rebuilt. A passing build is pushed to `elastic/<task>/<sid>`, and every result is written to the issue's signed journal.
- **GitHub fan-out.** Started by hand (`elastic` workflow, one issue number):
  1. `plan` (no model calls): the same gates as the paid runtime (stop switches, the dedicated App installation, main's branch rules, the task open, trusted, not `hold`, `needs-aj`, `needs-human` or `design:needed`), the task budget checked against what is left of the week, then the issue split into **lanes**: sub-tasks that depend on each other stay in one lane, so no job waits on another. Lanes are packed into at most `LEDGERSLAB_GHA_MAX_JOBS` jobs. The plan, the task's digest, this workflow run and each job's sub-tasks and spending limit are signed. The job limits are the sub-tasks' own shares, so together they never pass the task budget. That is how the week is shared out between jobs, which can't see each other's spend records: each job's own budget stops it at its part. Only one elastic run goes at a time, so the next is planned after this one has been charged, and a job started again under an old plan is refused (run all jobs again instead). The Tower's overall budgets lower what a run may plan. Other paid workflows use the same OpenRouter key, whose own limit, never above the weekly budget, holds across all of them.
  2. `lane` × up to `LEDGERSLAB_GHA_MAX_JOBS`: each job re-checks the gates and refuses if the task changed since it was planned, then runs its sub-tasks through all four roles with every configured vendor taking turns. Its results are signed.
  3. `merge`: every signature is checked, and a result counts only for the plan and run it was made under and for the sub-tasks that job was given; a sub-task reported twice, not in the plan, or done without three vendors other than its builder checking it is refused. The parts are merged into `elastic/<task>-<digest>/combined` (the digest of the full task key keeps two tasks apart) and **one** pull request is opened into staging. Before it opens, the runtime signs the combined commit together with every vendor that built or improved a part, and Quadrahelm QA never lets one of them review it. The record must be for the head under review, or be joined to it by QA's own signed fixes, whose vendors count as authors; otherwise a person reviews it, before any vendor is paid. The pull request then goes through the normal review, red team and Quadrahelm QA. Anything not done, or a conflict, means no pull request and the report says why. `main` never changes here.
- **Worker pool.** `python -m runtime elastic enqueue --issue N` plans a task into a shared state file; `python -m runtime elastic worker --vendor V --agent NAME` is one long-lived worker (for example one Render background worker process) that leases sub-tasks with heartbeats until stopped. The queue keeps the digest of the issue each task was planned from: a task that was changed, held or closed is skipped, with the reason on the audit log, and the worker goes on with the next one. Queueing a changed issue again is accepted when its items are the same. A `team:stop` stops every worker. A worker told to shut down (SIGTERM, for example by a new deploy) ends before its next model call or push, and gives its lease back; that is not a stop switch, so the same worker started again carries on. Workers share one SQLite state file, so they run as processes on one machine with one disk; spreading them over many machines needs the shared database described below.
- **Four vendors.** A builder never checks its own work and no vendor checks a sub-task twice, so review, red team and verify need three vendors besides the builder. Elastic runs refuse to start with fewer than four (`LEDGERSLAB_WORKFORCE_MODELS`).

Tested with fakes only (`tests/test_elastic_run.py`, zero paid calls): a 25-item task over 20 matrix jobs through all four roles into one pull request on a real git repository; 20 pool workers on one queue; a crashed worker's lease taken over and its late result refused; a stop mid-run with no further model call and no push; budget exhaustion mid-run with no pull request; per-claim spending limits; unknown charges; every gate; signature tampering, duplicates and self-review at the merge job; lane packing; and the workflow staying off.

## Many machines (part 3: `runtime/elastic_db.py`)

The worker pool above shares one SQLite file, so its workers run on one machine. Set `LEDGERSLAB_ELASTIC_DB_URL` to a Postgres database and the queue, its stop switches and a weekly spending ledger move there, so workers on any number of machines pull from one queue. Unset, nothing changes: the local SQLite file is used exactly as before.

- **Same rules on both.** Every queue transaction on Postgres first takes one transaction-scoped advisory lock, which serialises queue changes across all machines just as `BEGIN IMMEDIATE` does on one. The claim, fencing, lease expiry and takeover, late-result refusal, idempotent completion, cancellation, stop switches and vendor independence run the same code on both backends, and one set of contract tests passes on both (`tests/test_elastic_db.py`, run against a real Postgres 16).
- **Why not `SELECT … FOR UPDATE SKIP LOCKED`.** A claim's checks read other rows too: which vendors built or checked the sub-task, which dependencies are done, the stop switches. Locking only the candidate rows would let two machines read the same history and both pass a check only one should. The whole-queue lock keeps the guarantees identical; each transaction holds it for a few milliseconds (room for hundreds of claims a second), while an agent spends minutes per claim, so thousands of workers fit. If it ever becomes the limit, it can be split per task.
- **A crashed machine never wedges the queue.** Postgres releases the lock when the session ends; the crashed worker's lease expires and another worker takes it over, and its late result is refused.
- **The weekly ledger.** Before every claim, the agent's whole allowance is reserved against the weekly ceiling (`weekly_usd` in `LEDGERSLAB_PILOT_BUDGET`) in one locked transaction; a claim that doesn't fit is refused. A known charge settles the reservation; an unknown charge, or a lost lease, stays counted at the full allowance. However many machines run, elastic agents together never commit more than the ceiling. A reservation must be a finite amount above zero; the code and the database both refuse anything else. A lease still running when the week changes is checked before its next paid call: its whole allowance is held again in the new week (and stays counted in the old one), or, if it doesn't fit, the agent stops before spending. Weeks start Monday 00:00 UTC, like the agents' OpenRouter key; a lowered ceiling applies at once, a raised one only from the next week. The OpenRouter key's own limit remains the hard outer stop for all spending.
- **Stopping and restarting workers.** `python -m runtime elastic stop --scope SCOPE --reason WHY` and `python -m runtime elastic resume --scope SCOPE` set and lift a stop switch in the queue the workers use: the shared database when `LEDGERSLAB_ELASTIC_DB_URL` is set, else the local file. The scope is `elastic` (every elastic worker, the default), `peer:<agent>` or `vendor:<vendor>`. They work while elastic runs are switched off, make no model call and never read GitHub. The plain `python -m runtime stop` and `resume` reach only the local file, so they do not stop workers on a shared database. A worker that finds itself stopped exits: after `resume`, start it again.
- **What stays per machine.** Each worker keeps its own per-call spend records in its local state file; the signed journal on GitHub is unchanged.

### To run workers on many machines (AJ provisions; nothing here creates a service)

1. **A Postgres database**, for example Render Postgres (a paid plan: AJ's confirmation). A small instance is enough to start.
2. **Its URL as a secret**, `LEDGERSLAB_ELASTIC_DB_URL` (`postgresql://…`), entered by AJ on each worker service. Never in chat, commits or logs.
3. **Workers:** `pip install -r requirements.txt -r requirements-pool.txt`, then `python -m runtime elastic worker --agent <unique name> --vendor <vendor>` per worker, with `LEDGERSLAB_WORKER_POOL` set and the same secrets the agents use today. Start with 4 workers (one per vendor), then scale; `LEDGERSLAB_WORKER_POOL_MAX` caps the pool.

## What AJ decides and provisions

1. **Where to run beyond 20 at once.** Either stay on GitHub Actions (about 20 concurrent jobs on the current plan) or provision a worker pool, for example Render background workers (a paid plan; AJ's confirmation). Nothing here creates a service.
2. **Settings** (GitHub environment `ledgerslab-paid-dispatch`):
   - `LEDGERSLAB_ELASTIC=on`: switches real elastic runs on. Off by default.
   - `LEDGERSLAB_WORKFORCE_MODELS`: at least four models from different vendors (today's `LEDGERSLAB_PILOT_MODELS` has three).
   - `LEDGERSLAB_GHA_MAX_JOBS`: GitHub's concurrent-job limit for this account (default 20).
   - For a pool: `LEDGERSLAB_WORKER_POOL` (e.g. `render`) and `LEDGERSLAB_WORKER_POOL_MAX`; the pool's workers need the same secrets the agents use today, entered by AJ.
3. **The first demo** (only after the workflow wiring in #251 is merged and switched on, and with AJ's approval): one issue listing about 25 independent items (for example 25 small docs or test files), run with 20–25 agents at once on GitHub Actions.
   - Roles: 25 sub-tasks × 4 roles = 100 agent runs, plus the combined PR's review pipeline.
   - Estimated cost: about $0.20–$0.40 per role run from live references (a small docs task's full cycle cost about $0.30) gives roughly **$20–$40 for the sub-tasks plus about $4 for the combined PR**. Set the issue's `Budget: $40` line; the task stops there whatever happens, and the weekly cap ($300) still applies.
   - A single-agent baseline on the same issue (about $5–$10) gives the comparison #10 asks for.
