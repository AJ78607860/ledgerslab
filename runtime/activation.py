"""Paid Caliber work stays off until a human activates it.

The Ledger's Lab pilot command does not read this flag. Roles on this path:

- administrator: a person who sets the activation variable and environment
  protection; the runtime never changes either
- engineer, reviewer and QA: three distinct model vendors; a vendor does not
  review a stage it implemented
- approver: the protected-environment reviewer and the person who merges;
  the runtime never approves or merges
"""
from __future__ import annotations

from .github_app import AppAuthError, GitHubApp, select_installation, write_client
from .pilot_gates import verify_environment_approval

CALIBER_ENVIRONMENT = "ledgerslab-caliber-dispatch"
FLAG = "LEDGERSLAB_CALIBER_DISPATCH_ENABLED"
HOSTED_WORKFLOWS = frozenset({"caliber-agent", "caliber-readonly"})


def hosted_caliber_job(env) -> bool:
    """Repository CI also sets GITHUB_ACTIONS. Only the Caliber workflows pay."""
    return (env.get("GITHUB_ACTIONS") == "true"
            and env.get("GITHUB_WORKFLOW") in HOSTED_WORKFLOWS)


def assert_caliber_activation(env) -> None:
    """Caliber workflows must opt in. Other Actions jobs keep the paid-call flag."""
    if not hosted_caliber_job(env):
        return
    if env.get(FLAG) != "true":
        raise AppAuthError("Caliber paid dispatch is disabled")
    if env.get("LEDGERSLAB_CALIBER_ENVIRONMENT") != CALIBER_ENVIRONMENT:
        raise AppAuthError("Caliber paid dispatch requires its protected environment")
    pilot = (env.get("LEDGERSLAB_PILOT_APP_ID") or "").strip()
    caliber = (env.get("CALIBER_APP_ID") or "").strip()
    if pilot and caliber and pilot == caliber:
        raise AppAuthError("Caliber must use a different GitHub App from the Ledger's Lab pilot")


def verify_hosted_caliber_environment(env) -> None:
    """On a Caliber workflow, require an independent reviewer and no admin bypass."""
    if not hosted_caliber_job(env):
        return
    repo = (env.get("CALIBER_REPOSITORY") or "").strip()
    if not repo:
        raise AppAuthError("Caliber repository is not configured")
    app = GitHubApp(env.get("CALIBER_APP_ID", ""), env.get("CALIBER_APP_PRIVATE_KEY", ""))
    installation = select_installation(app, env.get("CALIBER_INSTALLATION_ID") or None)
    gh = write_client(app, installation, repo)
    verify_environment_approval(gh, CALIBER_ENVIRONMENT)
