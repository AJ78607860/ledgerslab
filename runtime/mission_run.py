"""Run approved Quadrahelm missions on connected repositories.

``.github/workflows/missions.yml`` (on ``main`` only) calls this in two steps:

* ``discover`` reads the signed mission records (``mission_records``) and lists
  each approved, unstopped task whose issue is still open in its repository;
* ``run`` advances one task with the same engine, three vendors, red team and
  exact-head CI as Ledger's Lab's own work (``live_pilot.advance_pilot``).

Every write is bounded:

* the token is minted for the one repository named in the record, with only
  contents, pull requests and issues write (``write_client`` refuses anything
  wider);
* the installation must be the one the operator connected, and must include the
  repository;
* the repository's base branch must require a person's approval of the latest
  push and its checks, with no bypass (``verify_branch_rules``); the runner never
  merges, and refuses a base branch called ``staging`` (where Ledger's Lab
  merges its own work by itself);
* each issue must still match the digest the operator approved;
* the week's spend on the repository (from the signed journals, so it carries
  across runs) stays within the lower of the project's budget and Ledger's
  Lab's own weekly budget; that cap is per repository, and the provider key's
  limit bounds spend across every repository; each task stays within the
  per-task cap the operator approved;
* a stop record, ``team:stop`` on the repository, ``LEDGERSLAB_STOP`` or the
  administrator's stop all halt the work. No model ever moves money.
"""
from __future__ import annotations

import dataclasses
import math
import os
import re

from .github_app import AppAuthError, GitHubApp, select_installation, write_client
from .mission_records import RecordError, fetch, ineligible, missions_repository
from .projects import Project

WORKFLOW = "missions.yml"
EVENTS = frozenset({"workflow_dispatch", "schedule"})
NEEDED = ("contents", "pull_requests", "issues")
CI_ONLY = "echo 'No local test command is set: the repository required checks test the pull request.'"


class MissionConfig:
    """Everything the runner needs from the environment; refuses gaps."""

    def __init__(self, env=os.environ):
        self.env = env
        self.repository = missions_repository(env)   # where the records live
        issue = env.get("LEDGERSLAB_MISSIONS_ISSUE", "")
        key = env.get("LEDGERSLAB_CONTROL_KEY", "")
        trusted = env.get("LEDGERSLAB_CONTROL_TRUSTED_IDS", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            raise ValueError("LEDGERSLAB_REPOSITORY (or LEDGERSLAB_CONTROL_REPOSITORY) is not set")
        if not issue.isdigit():
            raise ValueError("configure LEDGERSLAB_MISSIONS_ISSUE (the locked missions issue)")
        if len(key) < 32:
            raise ValueError("configure the administrator control key")
        if not re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", trusted):
            raise ValueError("configure LEDGERSLAB_CONTROL_TRUSTED_IDS")
        self.issue, self.key = int(issue), key.encode()
        self.trusted = {int(v) for v in trusted.split(",")}
        self.app_id = env.get("LEDGERSLAB_APP_ID", "")
        self.app_key = env.get("LEDGERSLAB_APP_PRIVATE_KEY", "")
        if not self.app_id or not self.app_key:
            raise ValueError("configure the connected-repository App (LEDGERSLAB_APP_ID and key)")

    def records(self, reader) -> dict[str, dict]:
        return fetch(reader, self.repository, self.issue, self.key, self.trusted)

    def app(self) -> GitHubApp:
        return GitHubApp(self.app_id, self.app_key)


def verify_context(env) -> None:
    """Paid mission work runs only from missions.yml on main of Ledger's Lab."""
    repo = env.get("LEDGERSLAB_REPOSITORY", "")
    workflow = f"{repo}/.github/workflows/{WORKFLOW}@refs/heads/main"
    if (env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_EVENT_NAME") not in EVENTS
            or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_REPOSITORY", "").lower() != repo.lower()
            or env.get("GITHUB_WORKFLOW_REF", "").lower() != workflow.lower()):
        raise AppAuthError("mission work requires the missions workflow on main")


def installation_for(app, record: dict) -> dict:
    """The operator's installation, which must include the record's repository
    and grant the write scopes a build needs."""
    installation = select_installation(app, str(record["installation"]))
    granted = installation.get("permissions") or {}
    if any(granted.get(k) != "write" for k in NEEDED):
        raise AppAuthError("the connected App lacks write access for missions; "
                           "ask the repository owner to accept the updated permissions")
    names = {r.get("full_name", "").lower() for r in app.installation_repositories(installation)}
    if record["repository"] not in names:
        raise AppAuthError("the installation no longer includes this repository")
    return installation


def discover(cfg: MissionConfig, reader, app_factory=None, stopped: bool = False) -> list[dict]:
    """Tasks of approved, unstopped missions that the runner would accept now:
    open, eligible, not on hold, and unchanged since approval. Oldest mission
    first. Anything else is left out, so no hourly run fails on it."""
    from .handover import task_digest
    if stopped:
        return []
    out = []
    app = (app_factory or cfg.app)()
    records = sorted(cfg.records(reader).values(), key=lambda r: r["issued_at"])
    for rec in records:
        if rec["stopped"]:
            continue
        try:
            installation = installation_for(app, rec)
            client = app.readonly_token(installation, rec["repository"])
        except AppAuthError:
            continue           # disconnected or narrowed since approval: nothing to run
        base = client.repo_path(rec["repository"])
        for t in rec["tasks"]:
            try:
                issue = client.get(f"{base}/issues/{t['issue']}") or {}
            except AppAuthError:
                continue        # deleted, transferred or unreadable: skip only this task
            if (ineligible(issue) is None and (issue.get("user") or {}).get("id") == t["author_id"]
                    and task_digest(rec["repository"], issue) == t["digest"]):
                out.append({"mission": rec["mission"], "issue": t["issue"],
                            "repository": rec["repository"]})
    return out


def task_status(rec: dict, issue: dict, task: dict) -> str | None:
    """Why a task won't run, in plain words, or None (used by Quadrahelm)."""
    from .handover import task_digest
    why = ineligible(issue)
    if why:
        return why
    if task_digest(rec["repository"], issue) != task["digest"]:
        return "changed since approval"
    return None


def week_spend(gh, records: list[dict], login: str, secret: bytes, since: float) -> float:
    """What mission work on this repository has cost since ``since``, from the
    signed journals on its issues: persistent across runs, unlike a runner's
    own ledger. Each journal is read whole, so every attempt is paired with its
    own result; costs posted since ``since`` count, and an attempt started since
    then with no signed result is charged as ``Handover.charged_usd`` charges
    it (the task's average signed stage cost, at least the fixed estimate).

    Scope: the repository's own mission tasks named in readable records. The
    provider key's limit is the bound across every repository."""
    from .handover import UNSETTLED_STAGE_USD, Journal, _usd
    settles = ("failed", "rejected", "inconclusive", "passed", "released")
    total, seen = 0.0, set()
    for rec in records:
        for t in rec["tasks"]:
            if (t["issue"], t["digest"]) in seen:
                continue
            seen.add((t["issue"], t["digest"]))
            open_starts, costs = [], []
            for event, at in Journal(gh, t["issue"], t["digest"], login, secret).read(timed=True):
                action = event.get("action")
                key = tuple(event.get(k) for k in ("stage", "attempt", "vendor", "peer", "head"))
                if action == "start":
                    open_starts.append((key, at))
                elif action in settles:
                    match = next((i for i in range(len(open_starts) - 1, -1, -1)
                                  if open_starts[i][0] == key), None)
                    if match is not None:
                        open_starts.pop(match)
                if "usd" in event:
                    usd = _usd(event)
                    if action in settles and action != "released":
                        costs.append(usd)
                    if at >= since:
                        total += usd
            average = sum(costs) / len(costs) if costs else 0.0
            total += sum(1 for _, at in open_starts if at >= since) * max(average, UNSETTLED_STAGE_USD)
    return round(total, 4)


def record_for(cfg: MissionConfig, reader, mission: str, issue: int) -> tuple[dict, dict]:
    rec = cfg.records(reader).get(mission)
    if rec is None or rec["stopped"]:
        raise RecordError("no approved, running mission with that id")
    task = next((t for t in rec["tasks"] if t["issue"] == issue), None)
    if task is None:
        raise RecordError("that issue is not part of the approved mission")
    if rec["base_branch"].lower() == "staging":
        raise RecordError("missions never merge: a base branch named staging is refused")
    return rec, task


def project_for(rec: dict, test_image: str | None) -> Project:
    # Connected repositories are third-party code: their tests always run in
    # the offline container, never on the runner next to its secrets.
    if not test_image or not re.fullmatch(r"sha256:[0-9a-f]{64}", test_image):
        raise ValueError("mission tests need the offline test image (a local immutable Docker image ID)")
    # No test command set: the repository's required checks are the test, on
    # the pull request's exact head. (The offline sandbox only has Python.)
    return Project(rec["repository"], rec["base_branch"], frozenset(rec["checks"]),
                   test_image, rec.get("test_command") or CI_ONLY)


def weekly_cap(rec: dict, policy) -> float:
    """The lower of the project's weekly budget and Ledger's Lab's own."""
    caps = [rec["weekly_usd"]]
    if policy is not None and policy.weekly_cap and math.isfinite(policy.weekly_cap):
        caps.append(policy.weekly_cap)
    return min(caps)


def policy_for(rec: dict, policy):
    from .budget import BudgetPolicy
    cap = weekly_cap(rec, policy)
    if policy is None:
        return BudgetPolicy(None, {}, None, None, cap)
    return dataclasses.replace(policy, weekly_usd=cap, total_usd=None)


__all__ = ["MissionConfig", "verify_context", "installation_for", "discover", "record_for",
           "project_for", "weekly_cap", "policy_for", "week_spend", "task_status", "WORKFLOW"]
