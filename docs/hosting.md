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
  cookie is HttpOnly, Secure, SameSite=Strict, and expires after 12 hours. It is
  signed with a key derived from `LEDGERSLAB_SESSION_SECRET` (a secret of 32 or
  more random characters) together with the admin password, so a deploy or
  restart keeps everyone signed in; changing either value signs everyone out,
  and a password change always ends sessions issued under the old password.
  Give staging and production different values, so a cookie from one never
  works on the other. Without it, the key lives only in
  the process and every deploy or restart signs everyone out. A value shorter
  than 32 characters stops the service from starting. Repeated wrong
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
| Host | `LEDGERSLAB_TEAM_SIGNIN` | setting | `on` switches on invite-only GitHub sign-in (#166); off by default |
| Host | `LEDGERSLAB_GITHUB_CLIENT_ID` | setting | the Ledger's Lab GitHub App's client ID |
| Host | `LEDGERSLAB_GITHUB_CLIENT_SECRET` | secret | a client secret generated in the App's settings; entered by AJ in Render only |

### Team sign-in with GitHub (invite only, #166)

People invited by an administrator sign in with their GitHub account. It uses the existing Ledger's Lab GitHub App's user sign-in (OAuth with a one-time `state` bound to the browser, and PKCE).

- **Invites.** Administrators invite and remove people by GitHub username (`/api/team/people`; the People screen follows once AJ approves the design). An invite is tied to the person's GitHub id at their first sign-in, so a renamed login can't pass it on. Removing someone ends their session at their next request. Every invite and removal is kept in an append-only history.
- **Roles.** An invited `admin` has the same access as the administrator password. A `member` reaches only `/`, `/team.js`, `/api/team/me` and sign-out. Every other route stays administrator-only (`MEMBER_PATHS` in `runtime/team.py`, guarded by a test).
- **Tokens.** The person's GitHub token stays in the Tower process's memory. It is never sent to the browser, logged, or stored in a database or ledger. A restart signs everyone out.
- **Setup (AJ).** In the GitHub App's settings, add the callback URLs `https://app.ledgerslab.ai/auth/github/callback` and `https://<staging host>/auth/github/callback`, and generate a client secret. In Render, set the three variables above. Then invite people.

## Limitations

- On a host without a persistent disk (Render's free plan), the dashboard's
  ledger is lost on restart or redeploy. Controls are restored from the
  control issue, but past spend is shown again only when later runs resend it
  (the cumulative `caliber-agent` ledger does; single `project-dispatch` runs
  do not). A persistent disk removes this limitation.
- Free Render services sleep when idle and take about a minute to wake.
  A run's ingest step may wait for the wake-up; it never fails the run.
