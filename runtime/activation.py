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

from .github_app import AppAuthError, InstallationClient
from .providers import urllib_transport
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
    if not pilot or not caliber:
        # Both ids must be known, or the separation below cannot be checked.
        raise AppAuthError("Caliber activation requires both LEDGERSLAB_PILOT_APP_ID and "
                           "CALIBER_APP_ID so App separation can be verified")
    if pilot == caliber:
        raise AppAuthError("Caliber must use a different GitHub App from the Ledger's Lab pilot")


def verify_hosted_caliber_environment(env, transport=None) -> None:
    """On a Caliber workflow, require the human approver and no admin bypass.

    The protected environment belongs to the repository running the workflow
    (Ledger's Lab), not to Caliber, so it is read with the job's own token,
    which the workflow scopes to ``actions: read``.
    """
    if not hosted_caliber_job(env):
        return
    repo = (env.get("GITHUB_REPOSITORY") or "").strip()
    token = (env.get("LEDGERSLAB_ENVIRONMENT_READ_TOKEN") or "").strip()
    if not repo or not token:
        raise AppAuthError("cannot read the Caliber environment's protection rules")
    reader = InstallationClient(token, {"actions": "read"}, transport or urllib_transport)
    reader.base = reader.repo_path(repo)
    verify_environment_approval(reader, CALIBER_ENVIRONMENT)
