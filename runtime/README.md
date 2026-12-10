# Runtime

Event-driven dispatcher for a flat team of interchangeable model peers (issue #4).

| Command | Cost | Purpose |
| --- | --- | --- |
| `python -m runtime simulate` | free | Fake workers, synthetic repository; latency, throughput, duplicates |
| `python -m runtime verify-caliber` | free | GitHub App auth; proves a read-only token and repository read |
| `python -m runtime pilot` | free | Aggregate PR backlog metrics, read-only |
| `python -m runtime smoke` | paid | One bounded call per provider |
| `python -m runtime pilot --review N` | paid | Independent read-only reviews of N PRs by three vendors |
| `python -m runtime stop` / `resume` | free | Global, `peer:<id>`, `vendor:<name>` or `provider:<name>` stop switch |

Configuration comes only from the environment (Actions secrets and variables):
`CALIBER_APP_ID`, `CALIBER_APP_PRIVATE_KEY`, optional `CALIBER_INSTALLATION_ID` and
`CALIBER_REPOSITORY`, the three provider keys, `LEDGERSLAB_BUDGET` (JSON, see
`runtime/budget.py`) and `LEDGERSLAB_STOP`. Paid calls need `LEDGERSLAB_PAID_CALLS=enabled`
and a non-zero budget; without both every paid call is refused before any request is sent.

Guarantees enforced in code and covered by `tests/`:
- atomic, expiring leases with fencing tokens in SQLite; stale results and stale commit evidence are rejected;
- priority finish-check, then improvement, then build; dependencies, holds and stops respected;
- no peer, and no underlying model vendor, touches the same task twice; tasks block rather than relax this;
- `merge:ready` requires two independent reviews plus green CI on the exact head commit; the runtime never merges;
- installation tokens are requested read-only and refused if they carry any write permission;
- reports contain booleans, counts and costs only; secrets are masked in logs.
