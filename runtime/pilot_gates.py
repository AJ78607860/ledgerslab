"""Verify paid pilot and human merge gates without changing repository settings."""
from __future__ import annotations

from urllib.parse import quote

from .github_app import AppAuthError, WRITE_SCOPES
from .handover import PILOT_ENVIRONMENT

GITHUB_ACTIONS_APP_ID = 15368
PILOT_PERMISSIONS = {key: level for key, level in WRITE_SCOPES.items() if key != "statuses"}


AUTONOMOUS_EVENTS = frozenset({"workflow_dispatch", "schedule", "issues", "workflow_run", "push"})


def verify_workflow_context(env, repository: str, autonomous: bool = False) -> None:
    """Paid work runs only from a workflow definition on main, which agents
    cannot change (they never write .github/ and their changes need a human merge)."""
    ref = "refs/heads/main"
    name = "ledgerslab.yml" if autonomous else "project-dispatch.yml"
    workflow = f"{repository}/.github/workflows/{name}@{ref}"
    events = AUTONOMOUS_EVENTS if autonomous else {"workflow_dispatch"}
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_EVENT_NAME") not in events
            or env.get("GITHUB_REF") != ref or env.get("GITHUB_REPOSITORY", "").lower() != repository.lower()
            or env.get("GITHUB_WORKFLOW_REF", "").lower() != workflow.lower()):
        raise AppAuthError("paid execution requires the approved "
                           + ("autonomous" if autonomous else "manual") + " workflow on main")


# Read-only extras the App may hold. "Variables: read" lets the durable worker
# confirm LEDGERSLAB_EXECUTOR=worker (one executor); it is never requested in
# a write token and grants no write.
OPTIONAL_READ = {"actions_variables": "read"}


def verify_pilot_installation(app, installation: dict, repository: str) -> None:
    """Inspect the whole selected installation using a downscoped read token."""
    if installation.get("repository_selection") != "selected":
        raise AppAuthError("pilot App must be installed on selected repositories")
    permissions = installation.get("permissions") or {}
    if (any(permissions.get(scope) != level for scope, level in PILOT_PERMISSIONS.items())
            or any((WRITE_SCOPES.get(scope) or OPTIONAL_READ.get(scope)) != level
                   for scope, level in permissions.items())):
        raise AppAuthError("pilot App permissions exceed or do not meet the pilot scope")
    repositories = app.readonly_token(installation).get("/installation/repositories?per_page=100")
    names = [repo.get("full_name", "").lower() for repo in repositories.get("repositories", [])]
    if repositories.get("total_count") != 1 or names != [repository.lower()]:
        raise AppAuthError("pilot App installation must see only the approved repository")


def verify_environment_approval(gh, environment: str) -> None:
    """Paid jobs need the human approver's per-run approval and no administrator bypass.

    Governance has one human approver. That person may also dispatch the run, so
    self-review prevention is not required here: independence of the work comes
    from the two AI reviewers (distinct vendors from the builder and from each
    other), the signed task digest and exact-head CI. The human approval itself
    cannot be skipped, because administrator bypass must be off.
    """
    env = gh.get(f"{gh.base}/environments/{environment}")
    reviewers = [rule for rule in env.get("protection_rules", [])
                 if rule["type"] == "required_reviewers"]
    if (not any(rule.get("reviewers") for rule in reviewers)
            or env.get("can_admins_bypass") is not False):
        raise AppAuthError("paid dispatch must require the human approver's environment approval with no bypass")


def verify_unattended_environment(gh, environment: str, branch: str) -> None:
    """Without a per-run reviewer, the paid secrets are guarded by where the
    environment may deploy from. Refuse unless only the base branch can."""
    env = gh.get(f"{gh.base}/environments/{environment}")
    policy = env.get("deployment_branch_policy") or {}
    if env.get("can_admins_bypass") is not False:
        raise AppAuthError("unattended dispatch requires environment admin bypass to be off")
    if policy.get("protected_branches") is True and policy.get("custom_branch_policies") is not True:
        return
    if policy.get("custom_branch_policies") is True:
        try:
            listed = gh.get(f"{gh.base}/environments/{environment}/deployment-branch-policies"
                            "?per_page=100").get("branch_policies", [])
        except AppAuthError:
            listed = None
        if listed is not None and [(p.get("name"), p.get("type", "branch")) for p in listed] == [
                (branch, "branch")]:
            return
    raise AppAuthError(f"unattended dispatch requires the environment to deploy only from {branch}")


def verify_github_gates(gh, project, per_run_approval: bool = True) -> None:
    """The human merge gate is always required. Per-run environment approval is
    required for the manual pilot only: autonomous runs replace it with the
    single switch, the provider's spending cap and the stop controls."""
    verify_branch_rules(gh, project)
    if per_run_approval:
        verify_environment_approval(gh, PILOT_ENVIRONMENT)
    else:
        verify_unattended_environment(gh, PILOT_ENVIRONMENT, project.base_branch)


def verify_branch_rules(gh, project) -> None:
    """The base branch requires a person's approval of the latest push, stale
    approvals dismissed, and the project's checks from GitHub Actions, with no
    bypass. Used for Ledger's Lab and for every mission repository."""
    branch = quote(project.base_branch, safe="")
    rules = gh.get(f"{gh.base}/rules/branches/{branch}")
    review_rules = [rule for rule in rules if rule["type"] == "pull_request"]
    check_rules = [rule for rule in rules if rule["type"] == "required_status_checks"]
    # One human approver: at least one approval of the latest reviewable push,
    # with stale approvals dismissed. The two AI reviews are enforced by the
    # runtime's merge gate, never counted as GitHub approvals.
    if not any(rule["parameters"].get("required_approving_review_count", 0) >= 1
               and rule["parameters"].get("dismiss_stale_reviews_on_push") is True
               and rule["parameters"].get("require_last_push_approval") is True
               for rule in review_rules):
        raise AppAuthError("main must require human approval of the latest push and dismiss stale reviews")
    if not any(project.checks <= {check["context"] for check in rule["parameters"]["required_status_checks"]
                                  if check.get("integration_id") == GITHUB_ACTIONS_APP_ID}
               for rule in check_rules):
        raise AppAuthError("main must require the trusted GitHub Actions checks")
    for ruleset_id in {rule.get("ruleset_id") for rule in review_rules + check_rules}:
        if not ruleset_id:
            raise AppAuthError("cannot verify effective ruleset bypass settings")
        ruleset = gh.get(f"{gh.base}/rulesets/{ruleset_id}")
        if ruleset.get("enforcement") != "active" or ruleset.get("current_user_can_bypass") != "never":
            raise AppAuthError("cannot verify that the pilot App has no ruleset bypass")
        # GitHub omits this list for callers without ruleset write access.
        # Maintainers verify the full list when provisioning branch protection.
        actors = ruleset.get("bypass_actors")
        if "bypass_actors" in ruleset and actors != [] and not (
                isinstance(actors, list) and len(actors) == 1 and founder_bypass(actors[0])):
            raise AppAuthError("required ruleset declares bypass actors beyond the founder's "
                               "pull-request bypass")


def founder_bypass(entry) -> bool:
    """The one ruleset bypass the agents accept (AJ's decision, 25 Dec 2026):
    organisation admins may merge a pull request past the approval rule when no
    second person is available, so the rule itself never has to be edited and
    put back. Pull-request mode only, so a direct push to the base branch stays
    refused, and a bypassed merge still needs green checks confirmed by the
    person using it. Any other actor, or an always-on bypass, refuses every run
    as before. Default: Hamza (or any approver who is not the last pusher)
    approves; this bypass is the founder's fallback."""
    return (isinstance(entry, dict) and entry.get("actor_type") == "OrganizationAdmin"
            and entry.get("bypass_mode") == "pull_request")
