# Runtime

Event-driven dispatcher for a flat team of interchangeable model peers (issue #4).

| Command | Cost | Purpose |
| --- | --- | --- |
| `python -m runtime simulate` | free | Fake workers, synthetic repository; latency, throughput, duplicates |
| `python -m runtime verify-caliber` | free | GitHub App auth; proves a read-only token and repository read |
| `python -m runtime pilot` | free | Aggregate PR backlog metrics, read-only |
| `python -m runtime serve` | free | Webhook endpoint (`/webhook`, `/healthz`) that wakes the dispatcher |
| `python -m runtime usage` | free | Cumulative calls, tokens and estimated cost |
| `python -m runtime provider-limits` | free | Checks provider hard limits where the API exposes them |
| `python -m runtime smoke` | paid | One bounded call per provider |
| `python -m runtime pilot --review N` | paid | Independent read-only reviews of N PRs by three vendors |
| `python -m runtime run --discover` | free | Autonomous queue: eligible issues in priority order (see `docs/autonomous.md`) |
| `python -m runtime run --issue N` | paid | Autonomous pass on one issue: build, improve, verify, CI, hand-off |
| `python -m runtime tenants sync\|list\|disconnect` | free | Multi-tenant App installations and authorised repositories (see `docs/multi-tenant.md`) |
| `python -m runtime mission --repo R --text "..."` | free | Profile an authorised repository and store a bounded mission plan, read-only |
| `python -m runtime stop` / `resume` | free | Global, `peer:<id>`, `vendor:<name>` or `provider:<name>` stop switch |

Configuration comes only from the environment (Actions secrets and variables):
`CALIBER_APP_ID`, `CALIBER_APP_PRIVATE_KEY`, optional `CALIBER_INSTALLATION_ID` and
`CALIBER_REPOSITORY`, the three provider keys, `LEDGERSLAB_WEBHOOK_SECRET` and `LEDGERSLAB_STOP`.

Spending: the hard limits set at each provider are the source of truth. Paid calls need
`LEDGERSLAB_PAID_CALLS=enabled` (set only in manually dispatched workflow runs). Every call's
tokens and estimated cost are recorded and reported. OpenRouter's key limit is checked through
its API and calls are refused if none is set; OpenAI and Anthropic limits are not readable with
standard keys and must be set in their consoles. `LEDGERSLAB_BUDGET` (JSON, see
`runtime/budget.py`) adds optional application limits.

Guarantees enforced in code and covered by `tests/`:
- atomic, expiring leases with fencing tokens in SQLite; stale results and stale commit evidence are rejected;
- priority finish-check, then improvement, then build; dependencies, holds and stops respected;
- no peer, and no underlying model vendor, touches the same task twice; tasks block rather than relax this;
- `merge:ready` requires two independent reviews plus green CI on the exact head commit; the runtime merges only into `staging` (autonomous mode), never into `main`;
- installation tokens are requested read-only and refused if they carry any write permission;
- reports contain booleans, counts and costs only; secrets are masked in logs.

## Control Tower

Install requirements, grant a separate token **read** access to the selected
repositories (Issues, Pull requests, Checks and Actions), and set
`LEDGERSLAB_TOWER_TOKEN` in the server environment. The server never sends the
token to the browser. Run it on loopback. For shared access, put it behind
authentication and restrict it to users authorised to see every configured
repository.

```bash
export LEDGERSLAB_REPOSITORY=AJ78607860/ledgerslab
export LEDGERSLAB_TOWER_FOCUS=8
python -m runtime --state /path/to/private/ledger.db tower --port 3000
```

Set `CALIBER_REPOSITORY` to the authorised repository and
`CALIBER_TOWER_FOCUS` to a comma-separated list of issue numbers. Arena only
connects when `ARENA_AUTHORISED=true` and `ARENA_REPOSITORY` is configured.
`LEDGERSLAB_PILOT_RUN` optionally loads a completed Caliber pilot workflow
report from Ledger’s Lab. Pick a run with a usage annotation on its `advance`
job. The historical report is cumulative by model request and displayed
separately from invocation-level measurements.

The dashboard reads SQLite without creating or migrating tables. A missing
ledger, an older unmapped task key, a stale heartbeat or an unreported metric
shows as unknown. Supply a private state directory shared with the runtime,
or a consistent SQLite backup copied to the dashboard host. Keep the database
out of public caches, artifacts, and screenshots. Provider requests record
numeric usage, requested and returned model separately, cost estimates, and
latency. Cached and reasoning counts are shown separately as provider-reported
subtotals. No prompts, tool payloads, raw responses or credentials are stored.
GenAI attribute mapping targets schema `1.37.0`; this MVP stores records locally.

## Administrator control centre

`/admin` on the Control Tower is the administrator's control centre (dark
mode). It is enabled when `LEDGERSLAB_CONTROL_DB` points at a persistent
SQLite file and `LEDGERSLAB_ADMIN_TOKEN_SHA256` holds the SHA-256 of an
administrator token (`printf %s "$TOKEN" | shasum -a 256`). Without the
digest, every control endpoint answers 503 and nothing can be changed.

```bash
export LEDGERSLAB_CONTROL_DB=/path/to/private/control.db
export LEDGERSLAB_ADMIN_TOKEN_SHA256=<64 hex characters>
python -m runtime --state /path/to/private/ledger.db tower --port 3000
# then open http://localhost:3000/admin
```

Controls, all enforced by the runtime rather than the page:

| Control | Enforced at |
|---|---|
| Master kill switch | dispatcher (no claims) and every model request |
| All LLMs off | every model request |
| Individual model on/off, function assignment, approved fallbacks | every model request; unregistered models are refused unless explicitly allowed |
| Project pause (Ledger’s Lab, Caliber, Arena) | dispatcher claim filter and every model request |
| Agent pause | dispatcher and every model request attributed to that agent |
| Hour/day/week/month budgets: overall, provider, model, project, agent, function | inside the reservation’s SQLite write transaction, so concurrent agents cannot jointly overspend |
| Per-task and per-request limits, alert thresholds, hard stop | the same transaction |

A refused request raises `ControlBlocked`. The dispatcher gives the lease
back without consuming a retry attempt and acknowledges the cancellation
request, so retries and restarts cannot get around a switch. Pushed commits,
PRs and recorded evidence are untouched. Resuming anything, allowing
unregistered models or turning off the hard stop needs the explicit
confirmation `RESUME`. Every change needs a reason and is stored as a new
version (append-only audit log). Concurrent edits are rejected unless they
name the current version. If the control state cannot be read or verified,
execution fails closed.

Budgets are configuration, not code: change them in the dashboard or with
`python -m runtime control change --change '{"budget":"overall","windows":{"week":100}}' --reason "..."`.
External provider limits, such as the OpenRouter key’s own weekly limit,
are not changed and remain the outer cap. Internal budgets can only make
spending stricter.

**Hosted runners.** GitHub Actions runs cannot see the dashboard’s local
file. When `LEDGERSLAB_CONTROL_ISSUE`, `LEDGERSLAB_CONTROL_KEY` (32+ bytes)
and `LEDGERSLAB_CONTROL_PUBLISH_TOKEN` (fine-grained, Issues write on
Ledger’s Lab only) are set on the dashboard host, every change is also
posted as an HMAC-signed record on that issue, and the dashboard shows
whether publication was confirmed. Runners read it with their own read-only
token when the repository variables `LEDGERSLAB_CONTROL_ISSUE`,
`LEDGERSLAB_CONTROL_TRUSTED_IDS` (administrator numeric ids) and
`LEDGERSLAB_CONTROL_REQUIRED=true` and the secret `LEDGERSLAB_CONTROL_KEY`
are set. Only signed records by those ids count, so the agents’ App cannot
forge or relax a control. **Lock the control issue** (collaborators only):
runners refuse an unlocked issue, read every page of comments, and fail
closed beyond 2,000 comments. If that happens, start a new locked issue. The newest
valid record by comment time wins, so rebuilding the dashboard’s control
store (which restarts version numbers) still takes effect. A failed
publication is retried from the dashboard at most every 30 seconds until
confirmed. Runners cache the record for 30 seconds and fail closed if it
cannot be refreshed within 2 minutes. `LEDGERSLAB_CONTROL_REQUIRED=true` is
not forced by default; set it once the control issue is live. Spend budgets on hosted
runners apply to the ledger visible to that run; the provider’s own cap
remains the cross-run bound.



The hosted job is manual, runs only on `main`, and uses the
`ledgerslab-paid-dispatch` environment and concurrency group. Its paid mode
requires `LEDGERSLAB_DISPATCH_ENABLED=true`. The existing Caliber workflows use
their own environment, credentials and group. The initial pilot allows one
Ledger’s Lab documentation task and writes Markdown under `docs/`. Agents
cannot edit workflow, runtime, tests or dependency controls through this route.

### Provision before preflight

1. Governance has one human approver supported by two independent AI
   reviewers. On `main`, require one approval of the latest reviewable push,
   stale-approval dismissal and the GitHub Actions `tests` check, with an
   active ruleset and no bypass actors. Require the human approver as reviewer
   in `ledgerslab-paid-dispatch`, disable environment admin bypass and restrict
   deployments to `main`. Self-review prevention is optional: the single human
   approver may dispatch and approve the same run. The two AI reviews are never
   counted as GitHub approvals; the runtime's merge gate requires them.
2. Install a dedicated GitHub App on Ledger’s Lab only. Set the pilot App and
   installation IDs and the pilot App private key in that environment. The App
   needs scoped Contents, Issues and PR write access and Checks read access.
   The pilot verifies that its installation sees only Ledger’s Lab and that
   the ruleset API reports `current_user_can_bypass: never` for the App.
   GitHub can hide the full bypass list from this caller. A maintainer checks
   that the list is empty in repository settings. Keep an
   independently generated 32-byte-or-longer `LEDGERSLAB_PILOT_HANDOVER_KEY`
   secret for the lifetime of the pilot. Rotating it during a task invalidates
   its handoffs and requires human recovery.
3. Set `LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS` to the numeric IDs of authorised
   human collaborators. Set `LEDGERSLAB_PILOT_MODELS` to three approved
   OpenRouter model IDs from distinct underlying vendors. Set
   `LEDGERSLAB_PILOT_KEY_LABEL` to the exact label of the existing
   `OPENROUTER_API_KEY` (or of an optional `LEDGERSLAB_PILOT_OPENROUTER_KEY`).
   The key's own limit must be weekly-resetting or non-resetting and no more
   than the configured weekly budget; the runtime never changes OpenRouter
   settings. Set `LEDGERSLAB_PILOT_BUDGET` to `{"weekly_usd": N}` with N at
   least the key's limit. There is no hard-coded amount.

Before every paid request the runtime reads the key's metadata and allows
only `min(limit_remaining, weekly_usd - usage_weekly - byok_usage_weekly)`.
OpenRouter enforces the key's limit atomically across every consumer. If that
limit excludes BYOK, any BYOK usage this week stops paid calls, because BYOK
charges would escape the atomic ceiling. Because
`usage_weekly` is reported by OpenRouter for the key, it aggregates every run
and every other workflow using the same key. Each paid run reports the
provider's weekly usage before and after, next to the runtime's own estimate.
A per-run SQLite ledger also enforces a rolling seven-day limit. Standard direct OpenAI and Anthropic API credentials do not expose
verified hard-cap evidence to this runtime. This pilot uses one billing
credential for all three distinct model vendors. It does not inherit direct
provider keys or route around the cap. Passing mock billing tests proves the
fail-closed behaviour. Passing a live preflight requires the configured
dedicated key to report the expected cap.

### Run after independent approval and merge

1. Select one new, small documentation issue authored by an authorised human.
   Require `agent-task` and `ready`; issue #8 is excluded. Review its exact
   title and body, then compute the approval digest from the GitHub response.

   ```bash
   gh api repos/AJ78607860/ledgerslab/issues/ISSUE_NUMBER |
     python -c 'import json, sys; from runtime.handover import task_digest; print(task_digest("AJ78607860/ledgerslab", json.load(sys.stdin)))'
   ```

2. Dispatch `project-dispatch` in `preflight` mode with the issue and digest.
   Have the environment reviewer cross-check both against the approved task.
   Preflight checks authorisation, repository protections and billing metadata
   without inference. Keep paid mode disabled until preflight passes.
3. Enable the workflow only for the approved pilot, then dispatch `advance`
   with the same inputs. GitHub approval is required per run. The agent opens
   a draft, an independent vendor improves it, and a third vendor verifies the
   exact head. The workflow allows up to 20 minutes for CI. If CI is still
   pending, approve a fresh run with the same issue and digest. It replays the
   signed verification and resumes CI without initialising model providers.
4. After the exact-head CI handoff appears on the draft, a maintainer reviews
   the evidence, marks the PR ready and gives (or withholds) the human approval.
   Only a human merges. Turn off paid dispatch after the one-task pilot.

Each function records a signed intent before any model call, so a retry keeps
its original vendor and consumes a bounded attempt. An edit to the approved
issue or an unsigned branch head stops the pilot. If a runner dies after
pushing and before recording the signed result, a maintainer must review the
unattributed branch before any restart. The agent cannot adopt it, overwrite
it or claim its verification.

Preflight also requires the issue to be labelled `agent-task` and `ready`,
and refuses `hold`, `needs-aj`, `needs-human` and `design:needed`. That is the
same queue rule the paid advance uses, so a green preflight is not reported
for a task the advance would hold.

### Caliber stays inactive

Paid Caliber workflows stay skipped, and inside `caliber-agent` and
`caliber-readonly` the `agent`, `smoke` and `pilot --review` commands refuse
to run, until an administrator sets `LEDGERSLAB_CALIBER_DISPATCH_ENABLED` to
exactly `true`. Repository CI and local runs keep the existing
`LEDGERSLAB_PAID_CALLS` gate. Do that only after
this pilot's preflight has passed and a human has reviewed activation. Those
jobs use the `ledgerslab-caliber-dispatch` environment. Before the variable
is turned on, that environment must require an independent reviewer, prevent
self-review and disable administrator bypass. Do not point them at the
unprotected legacy environment. Caliber must use a different GitHub App from
the Ledger's Lab pilot App, so the pilot installation can remain limited to
this repository. Set `LEDGERSLAB_PILOT_APP_ID` where the Caliber job can read
it (a repository variable is enough) as well as on the pilot environment.
The runtime still never approves or merges. The administrator sets the
variable and the environment; engineer, reviewer and QA are three distinct
model vendors; the approver is the environment reviewer and the person who
merges.

Elastic capacity and evaluation are tracked in #10. Persistent fleet
telemetry and dashboard coverage are tracked in #12.
