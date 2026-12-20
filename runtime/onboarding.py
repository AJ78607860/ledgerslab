"""Connect → discover → select → mission, for any authorised repository.

``onboard`` reads a repository through a repository-scoped read-only token,
builds its profile and backlog, and keeps the profile in the tenant's private
state directory. ``submit_mission`` turns a natural-language mission into a
stored, bounded plan. Neither writes to GitHub.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .backlog import peers_on, plan_backlog
from .missions import MissionStore, plan_mission
from .repo_profile import RepoProfile, discover
from .tenancy import TenantRegistry, tenant_dir, tenant_paths

PEER = "ledgerslab"
MAX_COMMENT_READS = 60


def _profile_path(state_root: str, installation_id: int, repository: str) -> Path:
    digest = hashlib.sha256(repository.lower().encode()).hexdigest()[:24]
    path = tenant_dir(state_root, installation_id) / "profiles"
    path.mkdir(exist_ok=True, mode=0o700)
    return path / f"{digest}.json"


def read_backlog(client, profile: RepoProfile, me: str = PEER) -> dict:
    base = client.repo_path(profile.repository)

    def pages(path):
        out = []
        for page in range(1, 6):
            batch = client.get(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}") or []
            out.extend(batch)
            if len(batch) < 100:
                return out
        return out

    pulls = pages(f"{base}/pulls?state=open")
    issues = [i for i in pages(f"{base}/issues?state=open") if "pull_request" not in i]
    stages = set(profile.labels.get("review_stages") or [])
    touched = {}
    for pr in sorted(pulls, key=lambda p: p["number"])[:MAX_COMMENT_READS]:
        if stages & {lbl.get("name") for lbl in pr.get("labels") or []}:
            touched[pr["number"]] = peers_on(
                pages(f"{base}/issues/{pr['number']}/comments"))
    out = plan_backlog(profile, pulls, issues, me, touched)
    # Titles for the people reading a suggestion; the plan itself never uses them.
    out["titles"] = {int(x["number"]): str(x.get("title") or "")[:200]
                     for x in [*pulls, *issues] if x.get("number") is not None}
    return out


def onboard(client, registry: TenantRegistry, installation_id: int, repository: str,
            state_root: str, me: str = PEER) -> dict:
    registry.authorise(installation_id, repository)
    profile = discover(client, repository)
    backlog = read_backlog(client, profile, me)
    _profile_path(state_root, installation_id, repository).write_text(
        json.dumps(profile.as_dict(), indent=2, sort_keys=True))
    return {"profile": profile, "backlog": backlog}


def submit_mission(client, registry: TenantRegistry, installation_id: int, repository: str,
                   text: str, actor: str, state_root: str, max_tasks: int = 10,
                   me: str = PEER) -> dict:
    found = onboard(client, registry, installation_id, repository, state_root, me)
    plan = plan_mission(text, found["profile"], found["backlog"], max_tasks)
    store = MissionStore(tenant_paths(state_root, installation_id)["missions"])
    mission = store.submit(repository, text, actor, plan)
    return {"mission": mission, "plan": plan, "backlog": found["backlog"],
            "profile": found["profile"].as_dict()}


def preview_mission(client, registry: TenantRegistry, installation_id: int, repository: str,
                    text: str, state_root: str, max_tasks: int = 10, me: str = PEER) -> dict:
    """The plan ``submit_mission`` would store, without storing a mission: what
    Quadrahelm suggests on the Projects page. GitHub reads only; no model is called
    and nothing is written to GitHub (``onboard`` caches the repository's
    profile in the tenant's own directory). Each task carries its issue or pull
    request title."""
    found = onboard(client, registry, installation_id, repository, state_root, me)
    plan = plan_mission(text, found["profile"], found["backlog"], max_tasks)
    titles = found["backlog"].get("titles") or {}
    for t in plan.get("tasks", []):
        t["title"] = titles.get(t.get("ref"), "") if t.get("ref") is not None else ""
    return plan
