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

from .missions import MissionStore
from .tenancy import CredentialBroker, TenantError, tenant_dir, tenant_paths

EXECUTION_NOTE = ("Planning only. Ledger's Lab does not yet run missions on connected "
                  "repositories: writes there are switched off until the reviewed execution "
                  "path is built.")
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
        return self._store(installation).get(mission_id)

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
                "plan": plan, "execution": EXECUTION_NOTE}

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


__all__ = ["Missions", "MissionsError", "EXECUTION_NOTE", "from_env", "TenantError"]
