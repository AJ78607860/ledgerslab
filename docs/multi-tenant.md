# Multi-tenant onboarding

Strategic context: [Founding Bible](AGENTIC_PLATFORM_VISION.md), human governance and tenant isolation ([FB-G](AGENTIC_PLATFORM_VISION.md#10-human-governance)).

Status: implemented and tested (read-only onboarding and mission planning). Execution of planned tasks on a customer repository reuses the existing three-vendor cycle and is the next step.

## Customer flow

1. **Connect GitHub.** The customer installs the existing Ledger's Lab GitHub App on a personal account or organisation and selects repositories. No personal access token is needed.
2. **Discovery.** `installation` and `installation_repositories` webhooks (HMAC-verified) or `python -m runtime tenants sync` record each installation as a tenant with the repositories it authorised. Removing a repository, suspending or uninstalling the App takes effect immediately.
3. **Select a repository and give a mission.** `python -m runtime mission --repo OWNER/NAME --text "..."` (the API that JARVIS and Slack call) profiles the repository, reads its backlog and stores a bounded plan in the tenant's own mission history.
4. **Set up the project and start.** On JARVIS → Projects the operator switches each connected repository on and sets its weekly budget and branch (stored in the tenant's own `projects.db`, with an append-only history). A planned mission shows each task's budget cap; the operator chooses tasks and presses **Go**, which records the approval in the mission history and marks it active. Nothing is written to the repository yet: the multi-project runner (issue #107) picks approved missions up once it is built and switched on. A plan never starts by itself.
5. **Watch.** Missions keep an append-only event history for JARVIS to display and replay.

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
