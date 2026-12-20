# Multi-tenant onboarding

Strategic context: [Founding Bible](AGENTIC_PLATFORM_VISION.md), human governance and tenant isolation ([FB-G](AGENTIC_PLATFORM_VISION.md#10-human-governance)).

Status: implemented and tested: onboarding, mission planning, and running approved tasks on a connected repository as pull requests that a person merges (#107, PR #112). Invite-only GitHub sign-in for the team is built and off by default (#166, [hosting](hosting.md#team-sign-in-with-github-invite-only-166)); members' own repository screens are next. Not yet: public sign-up, a practice project, and reviews of existing pull requests through missions.

## Customer flow

1. **Connect GitHub.** The customer installs the existing Ledger's Lab GitHub App on a personal account or organisation and selects repositories. No personal access token is needed.
2. **Discovery.** `installation` and `installation_repositories` webhooks (HMAC-verified) or `python -m runtime tenants sync` record each installation as a tenant with the repositories it authorised. Removing a repository, suspending or uninstalling the App takes effect immediately.
3. **Select a repository and give a mission.** `python -m runtime mission --repo OWNER/NAME --text "..."` (the API that Quadrahelm and Slack call) profiles the repository, reads its backlog and stores a bounded plan in the tenant's own mission history.
4. **Set up the project and start.** On Quadrahelm → Projects the operator switches each connected repository on and sets its branch, test command and weekly budget (stored in the tenant's own `projects.db`, with an append-only history). A planned mission shows each task's budget cap; the operator chooses tasks and presses **Go**. A plan never starts by itself.
   - The Tower checks what the runner will check, and refuses at Go anything it would refuse every hour: a base branch named `staging`; a branch not protected by an active ruleset that requires a person's approval of the latest push, dismisses stale approvals, requires checks from GitHub Actions and lets nobody bypass it (classic branch protection and third-party checks can't be verified); and issues the runner won't take (pull requests, closed, #8, opened by a bot or by someone outside the owners, members and collaborators, longer than 8,000 characters, or on hold). Those are left out and named. It fingerprints each remaining issue (`task_digest`), signs each task's budget cap (the cap the operator saw, never above the weekly budget), and posts one **signed, encrypted mission record** to the locked missions issue (`runtime/mission_records.py`). Without the runner configured, Go is refused and the mission stays planned. Reviews of existing pull requests are not run by missions yet.
   - **Privacy.** The missions issue may be in this public repository, so each record's contents are encrypted (AES-GCM, key derived from the control key) and its visible title names only the mission id. The runner's report and log stay on the runner; the job summary shows booleans only. The Control Tower receives the ledger privately.
   - `.github/workflows/missions.yml` (main only, hourly or on demand) runs `python -m runtime missions`: it trusts only records signed with the administrator control key by trusted ids; lists only tasks that are open, eligible, not on hold and unchanged since approval; mints a token for the one repository with contents, pull requests and issues write; checks the branch rules; and builds each task in turn (one at a time). Each task is built by one AI, reviewed by a different one, red-teamed and verified at the exact head, and tested in the offline container (repository code never runs on the runner itself; without the test image the run is refused). It never merges; it refuses a base branch named `staging`. Recruiting another builder and competitions run only on Ledger's Lab's own staging work, not in missions.
   - **Budget.** The week's spend on a repository is read from the signed journals on its issues before each run (each attempt paired with its result; one that ended without a signed cost is charged at the task's average stage cost), so it carries across runs; the run may spend only what is left of the lower of the project's weekly budget and Ledger's Lab's own. That cap is per repository: across all repositories, and together with Ledger's Lab's own work, spend is bounded by the provider key's limit. Each task stays within its signed cap, whatever its issue says. Keep the missions issue in use for the week: tasks whose records are no longer readable (a replaced issue) stop counting towards that week's total.
   - **Stopping.** Stop in Quadrahelm posts a signed stop record first, and shows "stopped" only once it is sent; if sending fails, the mission stays running and Stop can be pressed again. A running task re-reads the records before each stage, so a stop reaches it within one stage. If sending a Go fails, Quadrahelm withdraws it with a stop record; a mission whose Go failed is planned again rather than re-sent. Pausing or removing a project, and the emergency stop, send a stop record for every running mission. The runner also refuses to work while the master stop is on, while `LEDGERSLAB` is off or `LEDGERSLAB_STOP` is set, or when the repository has `team:stop`.
   - **Lessons.** Corrections that passed review and CI become candidate lessons when a change is handed to a person, on the repository's own `ll-memory` issue; failures become lessons too. A lesson guides the agents only after a person confirms it.
   - Founder setup, once: open and lock a "missions" issue and set `LEDGERSLAB_MISSIONS_ISSUE` (Actions variable and Tower environment); if records live in a separate control repository, set `LEDGERSLAB_CONTROL_REPOSITORY` in both places; create the `ledgerslab-missions` environment; add `LEDGERSLAB_APP_ID` (variable) and `LEDGERSLAB_APP_PRIVATE_KEY` (secret) for the connected-repository App; give that App contents, pull requests and issues **write** and have each repository owner accept the change; protect each repository's branch with a ruleset as above.
5. **Watch.** Missions keep an append-only event history for Quadrahelm to display and replay.

## Isolation

| What | How |
| --- | --- |
| Credentials | `CredentialBroker` mints a read-only token per call, scoped to one repository of the tenant's own installation. It refuses repositories the tenant did not authorise, suspended or disconnected tenants, and any token GitHub did not confirm as restricted to that repository. Writes through the broker are not enabled until the execution path is reviewed. |
| State | `tenant_paths()` gives each tenant its own directory (ledger, collective memory, missions, profiles), named by installation id only. |
| Events | Repository webhooks are applied only when the delivering installation authorised that repository, and only to that tenant's own store for that repository (`TenantStores`), so equal issue numbers or commits in two tenants never meet. |
| Audit | Tenant and mission histories are append-only (database triggers refuse updates and deletes). |
| Disconnect | `tenants disconnect --installation N [--purge]` revokes the tenant; `--purge` deletes only that tenant's state and keeps its audit trail. A person's disconnect is never undone by `tenants sync` or an `unsuspend` webhook: only the customer installing the App again, or an explicit human reconnect (`tenants reconnect --installation N`, which re-reads the authorised repositories from GitHub), lifts it. |
| Public logs | The `onboard` workflow mode is manual, needs `CALIBER_REPOSITORY`, and logs booleans only: no backlog, gaps or security posture of any customer. |

## Repository understanding

`repo_profile.discover` reads, with a read-only token: languages, frameworks, dependency managers, instruction files (`AGENTS.md`, `CLAUDE.md`, `CONTRIBUTING.md`, Copilot and Cursor rules, and team or rule documents they reference), the development branch the instructions name (checked against real branches, including the branch the team's open pull requests target), branches agents must never push to, branch protection and required checks (or the checks observed on the development branch, marked as not enforced), test commands, the label conventions for review stages, claims, holds, stop switches and a red trunk, and open work.

Repository text is untrusted. It can only propose facts that are then checked against the repository's structure, and it can only make the profile stricter. Missing essentials are reported as governance gaps with a question for a human:

- no instruction files, no development branch or no way to verify changes: no consequential writes;
- development branch unprotected or without required checks: no merges.

## Backlog and missions

`backlog.plan_backlog` supports two flows without repository-specific code:

- **Staged pull-request review** (`review:1` → `review:2` → `<who>:final`): Ledger's Lab joins as one more independent peer. A fix for a red development branch comes first, then final-stage reviews, then first-stage reviews, then ready issues. Held, claimed (`working:<peer>`), draft, off-branch and final-stage work is left alone, and a pull request this peer already worked on is never touched again.
- **Issue tasks** (`agent-task` + `ready`): each eligible issue becomes a build for the existing autonomous runtime.

`missions.plan_mission` maps the mission text onto a fixed set of intents (fix failing tests, clear the backlog, build the next eligible work, security audit), orders them, bounds the task count (at most 50) and states the merge policy. Mission text cannot add permissions, skip a review or merge into a production branch.
