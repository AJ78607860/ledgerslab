# EAMAOL elastic layer

Status: built and tested offline (`runtime/elastic.py`, `tests/test_elastic.py`). It has not yet run a paid task. Issue #10.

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
| GitHub Actions matrix | `GithubMatrixRunner` is an **offline allocation helper**: it computes how many of GitHub's concurrent jobs (`LEDGERSLAB_GHA_MAX_JOBS`, default 20) a task would use and how many would wait. Elastic matrix dispatch and next-run queueing are **not deployed** in this PR: no workflow consumes the allocation yet (the next PR, #251, wires it behind a switch that is off). | Helper and tests only |
| Worker pool (`WorkerPoolRunner`) | Up to `LEDGERSLAB_WORKER_POOL_MAX`; grows at once to the work available and shrinks by at most half a step, never below the workers holding leases. | Code and tests ready; needs AJ to provision |

Every worker runs `worker_loop`: claim, work while heartbeating, record, repeat. Because claims go through one database with `BEGIN IMMEDIATE`, tens or thousands of workers can share it without two holding the same lease (tested with 30 real threads on one file and 1,000 simulated workers).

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

## Not built yet (next PR)

- **The live agent function.** `worker_loop` takes any `agent_fn`. Wiring it to the existing agent (`runtime/agent.py`, one isolated workspace and branch per sub-task, the signed journal per stage) is the next step; it changes paid behaviour, so it comes with its own review.
- **The worker entry point on Render.** A `python -m runtime elastic work` loop for the pool, once AJ chooses the platform.
- **Workflow wiring.** The `discover` job would call `size_team` and spread one task's sub-tasks across the matrix instead of one job per task.

## What AJ decides and provisions

1. **Where to run beyond 20 at once.** Either stay on GitHub Actions (about 20 concurrent jobs on the current plan) or provision a worker pool, for example Render background workers (a paid plan; AJ's confirmation). Nothing here creates a service.
2. **Settings** (GitHub environment `ledgerslab-paid-dispatch`):
   - `LEDGERSLAB_GHA_MAX_JOBS`: GitHub's concurrent-job limit for this account (default 20).
   - For a pool: `LEDGERSLAB_WORKER_POOL` (e.g. `render`) and `LEDGERSLAB_WORKER_POOL_MAX`; the pool's workers need the same secrets the agents use today, entered by AJ.
3. **The first demo** (only after the workflow wiring in #251 is merged and switched on, and with AJ's approval): one issue listing about 25 independent items (for example 25 small docs or test files), run with 20–25 agents at once on GitHub Actions.
   - Roles: 25 sub-tasks × 4 roles = 100 agent runs, plus the combined PR's review pipeline.
   - Estimated cost: about $0.20–$0.40 per role run from live references (a small docs task's full cycle cost about $0.30) gives roughly **$20–$40 for the sub-tasks plus about $4 for the combined PR**. Set the issue's `Budget: $40` line; the task stops there whatever happens, and the weekly cap ($300) still applies.
   - A single-agent baseline on the same issue (about $5–$10) gives the comparison #10 asks for.
