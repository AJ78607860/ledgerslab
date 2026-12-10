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
- `merge:ready` requires two independent reviews plus green CI on the exact head commit; the runtime never merges;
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

## Project dispatch

The existing Caliber workflow remains available. `project-dispatch` supports an
explicit project, an optional issue number, and 10 simultaneous functions by
default. Set `--slots` from 1 to 50, subject to eligible workload and atomic
budget reservations. Each authorised route has a target repository, base
branch and required checks. Jobs request build, improvement or verification
and are claimed by interchangeable peers, with a different underlying vendor
required for each stage. The runtime can open a PR or submit evidence as a
comment. A maintainer owns approval and merge.

- Configure the selected route's `*_APP_ID`, `*_APP_PRIVATE_KEY`,
  `*_INSTALLATION_ID` and repository with the narrowly scoped GitHub App. The
  workflow uses its own repository for Ledger’s Lab. Arena additionally
  requires explicit authorisation, base branch and required check names.
- Configure the three provider keys and confirm provider hard spend limits.
  Set `LEDGERSLAB_BUDGET` with a positive `total_usd`; the same SQLite ledger
  also enforces per-task or per-provider limits when supplied.
- Run the reviewed workflow from the default branch after configuring the
  `paid-pilot` environment and setting `LEDGERSLAB_DISPATCH_ENABLED=true`.
  Ledger’s Lab receives dispatch on the second of the `agent-task` and
  `ready` labels, or by manual dispatch. Give an eligible issue `priority`
  to move it ahead of peers in the same stage. Existing holds, dependencies,
  stop switches and independent commit-specific review still apply.
- Ledger’s Lab builds a test image from reviewed requirements. For the other
  routes, configure the corresponding `*_TEST_IMAGE_REF` as an authorised,
  digest-pinned image with the project's test dependencies. For local CLI
  runs supply the local Docker image ID as `*_TEST_IMAGE`. Tests of agent edits
  run offline with a read-only checkout and no credentials in the container.
- A hosted dispatch gets an ephemeral ledger and a per-run application budget.
  A persistent worker can run the CLI against its private shared ledger for
  cumulative limits, history, and live heartbeats. GitHub Actions run and check
  evidence stays available even when the ephemeral ledger is gone.

The later instrumented optimisation stage still needs a durable private
collector, deployment events for DORA metrics, provider billing reconciliation,
alert routing, and a reviewed benchmark and promotion process. Missing sources
must remain visible in the dashboard until connected.
