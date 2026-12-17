"""JARVIS missions: connect, pick a repository, plan a mission, stop.

A thin layer over ``tenancy`` and ``onboarding`` for the command centre.
Everything here is read-only on GitHub: connecting is the customer
installing the GitHub App on GitHub itself, planning reads the repository
through a read-only installation token, and ``CredentialBroker.writer``
still fails closed, so a planned mission is a plan, not running work.

Customer details (repository names, plans) are returned only to the
operator and never written into the shared event stream.
"""
from __future__ import annotations

import os
import re
import secrets
import threading
import time
from pathlib import Path

from .missions import ACTIVE, PLANNED, MissionStore
from .project_settings import SettingsError, ready_to_start, settings_for
from .tenancy import CredentialBroker, TenantError, tenant_dir, tenant_paths
from .workforce import TASK_BUDGETS

EXECUTION_NOTE = ("Planning only. Ledger's Lab does not yet run missions on connected "
                  "repositories: writes there are switched off until the reviewed execution "
                  "path is built.")
QUEUED_NOTE = ("Approved and queued. The agents start on connected repositories once the "
               "multi-project runner (issue #107) is switched on; until then nothing is written "
               "to the repository.")
# A task's budget cap by kind: the same caps the workforce uses for task sizes.
KIND_CAP = {"build": TASK_BUDGETS["medium"], "fix_trunk": TASK_BUDGETS["medium"],
            "improve": TASK_BUDGETS["small"], "finish_check": TASK_BUDGETS["small"],
            "security_audit": TASK_BUDGETS["small"]}


def estimate(plan: dict) -> dict:
    """The most a plan may spend: each task's budget cap, by kind. A cap, not a
    forecast; Ledger's Lab does not guess a duration it hasn't measured."""
    caps = [KIND_CAP.get(t.get("kind"), TASK_BUDGETS["medium"]) for t in plan.get("tasks", [])]
    return {"tasks": len(caps), "max_usd": round(sum(caps), 2),
            "per_task": [{"id": t.get("id"), "max_usd": c}
                         for t, c in zip(plan.get("tasks", []), caps)]}
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,38}")


class MissionsError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


class Missions:
    def __init__(self, registry, state_root: str, app=None, events=None, app_slug=None,
                 clock=time.time, submit=None):
        self.registry, self.root, self.app = registry, state_root, app
        self.events, self.clock = events, clock
        slug = (app_slug or "").strip().lower()
        self.install_url = (f"https://github.com/apps/{slug}/installations/new"
                            if SLUG.fullmatch(slug) else None)
        self._broker = CredentialBroker(app, registry) if app is not None else None
        self._lock = threading.Lock()
        if submit is None:
            from .onboarding import submit_mission as submit
        self._submit = submit

    # -- reads -------------------------------------------------------------
    def _store(self, iid):
        return MissionStore(tenant_paths(self.root, iid)["missions"])

    def _stores(self):
        for t in self.registry.tenants():
            if tenant_dir(self.root, t.installation_id, create=False).exists():
                yield t, self._store(t.installation_id)

    def status(self) -> dict:
        tenants, missions = [], []
        for t in self.registry.tenants():
            tenants.append({"installation": t.installation_id, "account": t.account_login,
                            "account_type": t.account_type, "status": t.status,
                            "revoked_by": t.revoked_by, "repositories": list(t.repositories)})
        for t, store in self._stores():
            for m in store.list()[:20]:
                missions.append(dict(m, installation=t.installation_id))
        missions.sort(key=lambda m: m["created"], reverse=True)
        return {"app": "configured" if self.app is not None else "not configured",
                "install_url": self.install_url, "tenants": tenants,
                "missions": missions[:30], "execution": EXECUTION_NOTE}

    def get(self, installation, mission_id: str) -> dict | None:
        if not re.fullmatch(r"[0-9a-f]{16}", mission_id or ""):
            return None
        if self.registry.tenant(installation) is None:
            return None
        found = self._store(installation).get(mission_id)
        if found is not None:
            found["estimate"] = estimate(found["plan"])
        return found

    # -- operator actions ----------------------------------------------------
    def _need_app(self):
        if self.app is None:
            raise MissionsError("The Ledger's Lab GitHub App is not configured on this host "
                                "(LEDGERSLAB_APP_ID and LEDGERSLAB_APP_PRIVATE_KEY).")

    def sync(self, actor: str) -> dict:
        """Re-read which customers installed the App and which repositories
        they chose. GitHub reads only."""
        self._need_app()
        with self._lock:
            counts = self.registry.sync(self.app)
        self._log("missions.connections_synced", dict(counts))
        return counts

    def plan(self, installation, repository: str, text: str, actor: str, max_tasks: int = 10) -> dict:
        self._need_app()
        text = str(text or "").strip()
        if not text:
            raise MissionsError("Say what the mission is, for example: clear the pull request "
                                "backlog, then build the next feature.", 400)
        iid = installation or self.registry.installation_for(repository)
        client = self._broker.reader(iid, repository)  # checks the registry first
        result = self._submit(client, self.registry, iid, repository, text[:4000], actor=actor,
                              state_root=self.root, max_tasks=max(1, min(int(max_tasks), 50)))
        plan = result["plan"]
        self._log("missions.planned", {"tasks": len(plan.get("tasks", [])),
                                       "clarifications": len(plan.get("clarifications", []))})
        stored = self._store(iid).get(result["mission"]) or {}
        return {"mission": result["mission"], "installation": iid, "state": stored.get("state"),
                "plan": plan, "estimate": estimate(plan), "execution": EXECUTION_NOTE}

    # -- projects ------------------------------------------------------------
    def projects(self) -> list[dict]:
        """Every repository a connected installation authorised, with its settings
        and mission counts. Operator only (the route checks)."""
        out = []
        for t in self.registry.tenants():
            settings = settings_for(self.root, t.installation_id)
            missions = self._store(t.installation_id).list()
            for repo in t.repositories:
                s = settings.get(repo)
                mine = [m for m in missions if m["repository"] == repo]
                out.append({"installation": t.installation_id, "account": t.account_login,
                            "connection": t.status, "repository": repo, "settings": s,
                            "blocked": None if t.active else "The GitHub connection is not active.",
                            "start_blocked": ready_to_start(s) if t.active else
                            "The GitHub connection is not active.",
                            "missions": len(mine),
                            "active": sum(1 for m in mine if m["state"] == ACTIVE)})
        return out

    def set_project(self, installation, repository: str, changes: dict, actor: str) -> dict:
        iid = installation or self.registry.installation_for(repository)
        self.registry.authorise(iid, repository)       # only a repository the customer chose
        try:
            saved = settings_for(self.root, iid).update(repository, changes, actor)
        except SettingsError as exc:
            raise MissionsError(str(exc), 400) from None
        self._log("projects.settings_changed", {"fields": sorted(changes or {})})
        return saved

    def start(self, installation, mission_id: str, task_ids, actor: str) -> dict:
        """The operator approves a planned mission (all or some of its tasks).
        Checks the connection, the project's settings and the plan's own gates;
        records the approval in the mission's append-only history and marks it
        active. Nothing is written to the repository here: the multi-project
        runner picks approved missions up once it is switched on (#107)."""
        if self.registry.tenant(installation) is None:
            raise MissionsError("no such mission", 404)
        store = self._store(installation)
        m = self.get(installation, mission_id)
        if m is None:
            raise MissionsError("no such mission", 404)
        repo = m["repository"]
        self.registry.authorise(installation, repo)
        if m["state"] != PLANNED:
            raise MissionsError(f"This mission is {m['state']}; only a planned mission can start.", 409)
        why = ready_to_start(settings_for(self.root, installation).get(repo))
        if why:
            raise MissionsError(why, 409)
        plan = m["plan"]
        if plan.get("clarifications"):
            raise MissionsError("Answer the plan's open questions first: "
                                + "; ".join(plan["clarifications"])[:300], 409)
        if not plan.get("writes_allowed"):
            raise MissionsError("This repository isn't ready for agents to write to it: "
                                + ", ".join(plan.get("governance_gaps") or ["see the plan"])[:300], 409)
        known = {t["id"] for t in plan.get("tasks", [])}
        chosen = [str(t) for t in (task_ids or known)]
        if not chosen or not set(chosen) <= known:
            raise MissionsError("Choose one or more of the plan's tasks.", 400)
        picked = {"tasks": [t for t in plan["tasks"] if t["id"] in chosen]}
        est = estimate(picked)
        store.record(mission_id, actor, "approved", tasks=sorted(chosen), max_usd=est["max_usd"])
        store.set_state(mission_id, ACTIVE, actor)
        self._log("missions.approved", {"tasks": len(chosen)})
        return {"mission": mission_id, "state": ACTIVE, "tasks": sorted(chosen),
                "estimate": est, "execution": QUEUED_NOTE}

    def stop(self, installation, mission_id: str, actor: str) -> dict:
        """Stop one mission. Finished work stays as open pull requests."""
        m = self.get(installation, mission_id)
        if m is None:
            raise MissionsError("no such mission", 404)
        if m["state"] in (PLANNED, ACTIVE):
            self._store(installation).set_state(mission_id, "stopped", actor)
            self._log("missions.stopped", {"missions": 1})
        return {"mission": mission_id, "state": "stopped"}

    def stop_all(self, actor: str) -> int:
        """Emergency stop for every tenant's planned and active missions."""
        stopped = 0
        for _t, store in self._stores():
            stopped += store.stop_all(actor)
        if stopped:
            self._log("missions.stopped", {"missions": stopped})
        return stopped

    def _log(self, kind, data):
        if self.events is not None:
            self.events.add(f"missions:{secrets.token_hex(8)}", self.clock(), kind, data)


def from_env(events=None, env=os.environ):
    """Missions for the Tower, or None when JARVIS_MISSIONS=off. The App is
    optional: without it JARVIS shows connections as not configured."""
    if env.get("JARVIS_MISSIONS", "on").lower() in ("off", "0", "false"):
        return None
    from .github_app import GitHubApp
    from .tenancy import registry_from_env
    root = env.get("LEDGERSLAB_TENANT_ROOT") or ".ledgerslab"
    Path(root).mkdir(parents=True, exist_ok=True, mode=0o700)
    app_id = env.get("LEDGERSLAB_APP_ID") or ""
    key = env.get("LEDGERSLAB_APP_PRIVATE_KEY") or ""
    app = GitHubApp(app_id, key) if app_id and key else None
    return Missions(registry_from_env(env), root, app=app, events=events,
                    app_slug=env.get("LEDGERSLAB_APP_SLUG"))


__all__ = ["Missions", "MissionsError", "EXECUTION_NOTE", "QUEUED_NOTE", "estimate", "from_env",
           "TenantError"]
