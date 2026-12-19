# Long-running agents

## Today

- [The autonomous workflow](../.github/workflows/ledgerslab.yml) discovers
  eligible issues and runs a `work` matrix job per selected task, with a
  55-minute job timeout. The job drives a stage of the autonomous cycle;
  the workflow is not a durable scheduler for individual agent steps.
- [`runtime/agent.py`](../runtime/agent.py) defaults to 30 steps per agent
  invocation. It keeps the conversation in process and already reduces
  older tool results, including stale reads. That is not a durable summary
  of earlier turns or a way to restore the conversation after a crash.
- [`runtime/live_pilot.py`](../runtime/live_pilot.py) has a build-attempt
  checkpoint, described in [Autonomous execution](autonomous.md): unfinished
  work can be saved on a separate checkpoint branch with its base and notes
  recorded in the journal. This supports a later attempt, not resumption
  at the last completed step after an arbitrary interruption.
- [`runtime/store.py`](../runtime/store.py) implements a SQLite task queue,
  expiring leases, fencing and run heartbeat state. The local dispatcher in
  [`runtime/__main__.py`](../runtime/__main__.py) uses the store; the stage
  path in [the autonomous workflow](../.github/workflows/ledgerslab.yml)
  does not use those leases to run agent steps.
- [`runtime/providers.py`](../runtime/providers.py) has adapters for OpenAI,
  Anthropic and OpenRouter. An adapter uses its configured key for its own
  endpoint and checks the budget before sending a request. This is not one
  key for the entire team, nor automatic failover for one assigned model.

## Goal

Let an agent work for hours without needing a single process to stay alive.
A restart should restore the last committed step, not start the stage again.
No run should stall silently: expose its latest progress, next retry and
absolute deadline, and alert when it stops making progress.

Every run must end as **done**, **failed** or **needs-human**, with a reason
and evidence. Done means the assigned work passed its required gates, not
that it was promoted to main. Failed includes deliberate cancellation;
needs-human covers cases where safe continuation requires a decision.
A retry is not a terminal state, and cannot extend a run's deadline.

## Durable execution

The rest of this document is a proposal, not a description of shipped work.
Compare the options on the same unit: one durable step per model/tool turn.

| Option | Cost and operations | Python and hosting |
| --- | --- | --- |
| Temporal | Managed service adds usage charges; running the service and its backing stores adds operational work. Strong workflow history and retry controls. | Python SDK; managed or self-hosted. Workflow code must obey replay constraints. |
| DBOS on Postgres | Can share a managed Postgres footprint for a small trial. Budget for worker compute, database capacity, backups and recovery drills. | Python library with Postgres-backed execution; application and database can be self-hosted. |
| Render Workflows | Managed execution reduces scheduler operations. Cost depends on compute, retries and retained state; confirm limits and pricing before a trial. | Evaluate Python SDK and step recovery in a prototype. Treat the service as Render-hosted, not as a self-hosting option. |

Start with **DBOS on Postgres**. It fits a Python runtime and gives a small
team a route to self-hosting without operating a separate workflow service.
This is a starting recommendation, not a price or reliability claim. Measure
cost per completed task, including idle workers, storage and retry overhead;
revisit Temporal if recovery or scheduling needs justify the extra operations.

Give each run, stage and step a stable identifier. Record the input revision,
context version, intended action, output reference, resulting workspace
revision and budget outcome. Resume from the last committed step with a
fresh workspace reconstructed from that revision and its snapshot or patch.
Keep bulky artefacts out of the workflow record, with access and retention
limits. Record test results against the exact revision they exercised.

A checkpoint does not make external calls exactly once. Record intent before
side effects, and use stable operation IDs where supported. Reconcile an
uncertain push or comment against remote state before retrying it. Do not
blindly resend a model request if its result or charge is unknown. If the
outcome cannot be reconciled safely, stop as needs-human. Checkpoints do
not make a model's unfinished changes eligible for promotion.

## Long-lived workers

Run Python workers outside GitHub Actions. Keep one authoritative owner of
claims, and carry the lease, fencing token and heartbeat contract from
[`runtime/store.py`](../runtime/store.py) into the shared Postgres store before
running across hosts. Do not point several hosts at a shared SQLite file or
let the workflow engine and dispatcher grant independent claims.

Renew leases while work is active; separately record progress on completed
steps. A live heartbeat does not excuse a stuck step. On expiry, a replacement
worker must claim with a newer fence and recover from the durable record.
Check the fence on checkpoint commits, stage transitions and before external
writes. Since a remote service may not enforce our fence, use conditional
writes or reconcile pending operations before the replacement acts.

Check the task hold, cancellation and repository kill switch before claiming,
resuming, starting each step and publishing results. If control state cannot
be read, do not start or publish. On cancellation, revoke the claim, stop the
local subprocess where possible and settle any outstanding calls. A global
stop blocks new work; restarting the pool must not clear that stop. An
independent watcher alerts on stale progress and enforces the run deadline.

## Context

Keep the stage brief, guardrails, recent turns and unresolved decisions in
full. Compact older turns at a token threshold into a versioned summary of
what was tried, what is still open and where the evidence lives. Keep source
references and the original checkpoint separately; a summary is not proof
that a test passed and cannot change policy. If compaction fails, resume
from the prior checkpoint or stop visibly rather than dropping evidence.

Carry a scoped scratch record between build, improve, red-team and verify:
issue and revision, constraints, decisions, open questions, test results and
artefact references. Mark who wrote each entry and which revision it concerns.
Notes are untrusted input; reviewers must check them against the artefacts.
Share only what the receiving stage needs, not private reasoning or a prior
reviewer's verdict where that would compromise independent judgement.

Use validated lessons from [`runtime/memory.py`](../runtime/memory.py) as
scoped, attributable guidance, separate from run scratch. Record the lessons
and versions used so a restart can explain its input. A useful scratch entry
is not a lesson until it passes the validation process; neither can override
controls. This follows FB-C7's distinction between experience and evidence.

## Provider failover

Give each eligible vendor a second authorised route, where available, and
an allowlist of fallback models. A route is how a request reaches a model,
not a new vendor identity. Record the actual vendor, model and route, including
when a gateway is used; do not count a gateway and a direct connection to
its upstream vendor as independent reviewers. Keep keys scoped to their routes.

Use bounded backoff for transient failures. If the primary route stays down,
try the alternate route or an approved fallback model for the assigned vendor.
Record the reason and charge each attempt against the same run budget. Do
not retry a policy or budget refusal on another route. Recheck eligibility
against the authorship history of the candidate revision: no model reviews
its own work, and switching models does not remove a vendor exclusion. If
no eligible route remains after bounded retries, report needs-human.

## Governance kept

Preserve three distinct vendors for the required independent roles and keep
the red-team stage. Missing independent capacity means waiting within the
run deadline or asking a human, not collapsing roles. Require successful CI
on the exact candidate head; any head change invalidates that evidence.
Only a human may promote to main. Workers must not have that permission.

Reserve budget before a call or retry and reconcile actual spend afterwards.
Apply the same ceilings across workers, resumes and routes. If the budget
store is unavailable, a reservation is refused or past spend cannot be
established, fail closed. Scaling to eligible demand (FB-C6) and replacing
models (FB-C9) must not weaken those limits or independence.

## Phases

1. **Prove recovery locally.** Use fake providers and a disposable repository.
   Accept when a restarted run lands on the same revision and next step as
   an uninterrupted run. Test crashes before and after checkpoint commit,
   and between an external write and recording its result.
2. **Move one worker off Actions.** Keep Actions for CI and compare exact-head
   evidence. Accept when a run survives a worker restart and a deliberately
   stuck step becomes visible and reaches a terminal state by its deadline.
   Test competing claims, fence loss, cancellation and the kill switch during
   a step and before publication.
3. **Bound context and carry handoffs.** Accept when a scripted run longer than
   one context window preserves constraints, unresolved items and evidence
   across all four stages. Test stale revision evidence, untrusted scratch
   entries and isolation between tasks; compare against a memory-off run.
4. **Enable fallback and scale gradually.** Accept when a simulated outage
   completes through an eligible fallback or ends visibly as needs-human.
   Test model and vendor exclusions, exact-head invalidation, unavailable
   budget state and concurrent reservations. Before expanding the pool,
   review cost per accepted task and recovery evidence with a human.
