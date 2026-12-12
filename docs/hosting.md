# Hosting the Control Tower

The Control Tower can run as a hosted web service (for example on Render) so the
administrator can watch agents, spending and controls from any device.

```
python -m runtime --state /tmp/ledger.db tower --hosted
```

## What hosted mode does

- **Sign-in on every page.** Only `/login` and `/healthz` are public. The
  administrator signs in with the password held in `LEDGERSLAB_ADMIN_TOKEN`
  (12 or more characters, kept in the host's secret environment). The session
  cookie is HttpOnly, Secure, SameSite=Strict, signed with a per-process secret,
  and expires after 12 hours. A restart signs everyone out. Repeated wrong
  passwords lock sign-in for a while.
- **Listens on `$PORT` on all interfaces** and accepts only the public host
  names in `LEDGERSLAB_TOWER_HOST` (one name, or a comma-separated list such
  as a custom domain) plus Render's `RENDER_EXTERNAL_HOSTNAME`. Both are
  accepted together, so the platform address keeps working while a custom
  domain such as `app.ledgerslab.ai` is switched on. Any other `Host` is
  refused.
- **Real run records.** At the end of every `project-dispatch` and
  `caliber-agent` run, the workflow sends that run's ledger (spend, tokens,
  worker runs, tasks, audit) to `POST /api/ingest`, signed with HMAC-SHA256
  under `LEDGERSLAB_TOWER_INGEST_SECRET`. Rows already received are ignored,
  so resending a cumulative ledger never double-counts spend. Prompts, model
  output and credentials are not part of the ledger and are never sent. The
  step is skipped when `LEDGERSLAB_TOWER_INGEST_URL` is not set and never fails
  the run.
- **Controls survive restarts.** On start, a fresh control store adopts the
  newest signed record from the locked control issue. A fresh store is never
  published over the runners' controls, so a restart cannot undo a kill switch.

## Configuration

| Where | Name | Kind | Purpose |
|---|---|---|---|
| Host | `LEDGERSLAB_CONTROL_DB` | setting | control store path |
| Host | `LEDGERSLAB_ADMIN_TOKEN` | secret | administrator password |
| Host | `LEDGERSLAB_TOWER_INGEST_SECRET` | secret | 32+ random characters; same value as on GitHub |
| Host | `LEDGERSLAB_TOWER_TOKEN` | secret | fine-grained read-only GitHub token for live PR, CI and review data |
| Host | `LEDGERSLAB_CONTROL_ISSUE`, `LEDGERSLAB_CONTROL_TRUSTED_IDS` | setting | control issue and administrator ids |
| Host | `LEDGERSLAB_CONTROL_KEY` | secret | control signing key; same value as on GitHub |
| Host | `LEDGERSLAB_CONTROL_PUBLISH_TOKEN` | secret | fine-grained token, Issues read and write on this repository only |
| GitHub | `LEDGERSLAB_TOWER_INGEST_URL` | variable | `https://<host>/api/ingest` |
| GitHub | `LEDGERSLAB_TOWER_INGEST_SECRET` | secret | same value as on the host |

## Limitations

- On a host without a persistent disk (Render's free plan), the dashboard's
  ledger is lost on restart or redeploy. Controls are restored from the
  control issue, but past spend is shown again only when later runs resend it
  (the cumulative `caliber-agent` ledger does; single `project-dispatch` runs
  do not). A persistent disk removes this limitation.
- Free Render services sleep when idle and take about a minute to wake.
  A run's ingest step may wait for the wake-up; it never fails the run.
