"""Multi-tenant onboarding through the existing GitHub App.

A tenant is one GitHub App installation: a personal account or an
organisation that clicked "Connect GitHub" and authorised Ledger's Lab for
selected repositories. Nothing else identifies a customer, so no personal
access tokens and no per-agent configuration are needed.

Isolation ([FB-G](../docs/AGENTIC_PLATFORM_VISION.md#10-human-governance)):

* Credentials: tokens are minted per call, scoped to one repository of the
  tenant's own installation, and refused for any repository the tenant has
  not authorised or once the tenant is suspended or disconnected.
* State: every tenant has its own directory (ledger, collective memory,
  missions) named only by its installation id. No path is ever built from
  repository or account text.
* Audit: every lifecycle change is appended to the tenant's audit trail.

Webhook payloads are untrusted: only structural fields (ids, logins, repository
full names, actions) are read; free text is never interpreted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .github_app import AppAuthError, GitHubApp, InstallationClient

ACTIVE, SUSPENDED, REVOKED = "active", "suspended", "revoked"
HUMAN = "human"
REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
  installation_id INTEGER PRIMARY KEY,
  account_login TEXT NOT NULL,
  account_type TEXT NOT NULL,
  status TEXT NOT NULL,
  revoked_by TEXT,
  created REAL NOT NULL,
  updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS repositories (
  installation_id INTEGER NOT NULL REFERENCES tenants(installation_id),
  full_name TEXT NOT NULL,
  added REAL NOT NULL,
  PRIMARY KEY (installation_id, full_name)
);
CREATE TABLE IF NOT EXISTS tenant_audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  installation_id INTEGER NOT NULL,
  ts REAL NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS tenant_audit_append_only_u BEFORE UPDATE ON tenant_audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS tenant_audit_append_only_d BEFORE DELETE ON tenant_audit
BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
"""


class TenantError(PermissionError):
    pass


@dataclass(frozen=True)
class Tenant:
    installation_id: int
    account_login: str
    account_type: str  # "User" or "Organization"
    status: str
    repositories: tuple[str, ...]
    revoked_by: str | None = None

    @property
    def active(self) -> bool:
        return self.status == ACTIVE


def _repo(name) -> str:
    name = str(name or "").strip()
    if not REPO_NAME.fullmatch(name):
        raise ValueError("invalid repository name")
    return name.lower()


def _iid(value) -> int:
    iid = int(value)
    if iid <= 0:
        raise ValueError("invalid installation id")
    return iid


class TenantRegistry:
    """Durable record of which installation authorised which repositories."""

    def __init__(self, path: str = ":memory:", clock=time.time):
        self.clock = clock
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def _tx(self, fn):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                out = fn(self.db)
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")
            return out

    def _audit(self, db, iid: int, actor: str, action: str, **detail):
        db.execute("INSERT INTO tenant_audit(installation_id, ts, actor, action, detail) "
                   "VALUES (?,?,?,?,?)", (iid, self.clock(), actor, action,
                                          json.dumps(detail, sort_keys=True)))

    # -- lifecycle -------------------------------------------------------
    def connect(self, installation_id, account_login: str, account_type: str,
                repositories=(), actor: str = "github", reconnect: bool = False) -> Tenant:
        """Record an installation as an active tenant. A tenant a person
        disconnected stays revoked unless ``reconnect`` is set: a fresh
        ``installation.created`` from GitHub (the customer installed the App
        again) or an explicit human action."""
        iid = _iid(installation_id)
        login = str(account_login or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", login):
            raise ValueError("invalid account login")
        kind = "Organization" if account_type == "Organization" else "User"
        repos = sorted({_repo(r) for r in repositories})

        def fn(db):
            now = self.clock()
            row = db.execute("SELECT status, revoked_by FROM tenants WHERE installation_id=?",
                             (iid,)).fetchone()
            if row is not None and row["revoked_by"] == HUMAN and not reconnect:
                # A person disconnected this customer: a sync or GitHub
                # replaying state never undoes that.
                self._audit(db, iid, actor, "reactivation_refused")
                return False
            if row is None:
                db.execute("INSERT INTO tenants(installation_id, account_login, account_type, "
                           "status, revoked_by, created, updated) VALUES (?,?,?,?,?,?,?)",
                           (iid, login, kind, ACTIVE, None, now, now))
            else:
                db.execute("UPDATE tenants SET account_login=?, account_type=?, status=?, "
                           "revoked_by=NULL, updated=? WHERE installation_id=?",
                           (login, kind, ACTIVE, now, iid))
            db.execute("DELETE FROM repositories WHERE installation_id=?", (iid,))
            db.executemany("INSERT INTO repositories VALUES (?,?,?)",
                           [(iid, r, now) for r in repos])
            self._audit(db, iid, actor, "reconnect" if reconnect else "connect",
                        repositories=len(repos))
            return True
        self._tx(fn)
        return self.tenant(iid)

    def add_repositories(self, installation_id, names, actor="github") -> None:
        iid = _iid(installation_id)
        repos = sorted({_repo(r) for r in names})

        def fn(db):
            self._require(db, iid)
            db.executemany("INSERT OR IGNORE INTO repositories VALUES (?,?,?)",
                           [(iid, r, self.clock()) for r in repos])
            self._audit(db, iid, actor, "repositories_added", count=len(repos))
        self._tx(fn)

    def remove_repositories(self, installation_id, names, actor="github") -> None:
        iid = _iid(installation_id)
        repos = sorted({_repo(r) for r in names})

        def fn(db):
            self._require(db, iid)
            db.executemany("DELETE FROM repositories WHERE installation_id=? AND full_name=?",
                           [(iid, r) for r in repos])
            self._audit(db, iid, actor, "repositories_removed", count=len(repos))
        self._tx(fn)

    def set_status(self, installation_id, status: str, actor="github",
                   by: str = "github") -> bool:
        """Change a tenant's status. ``by`` is who decided: "human" or
        "github". Only a human reconnect lifts a human revocation."""
        if status not in (ACTIVE, SUSPENDED, REVOKED) or by not in (HUMAN, "github"):
            raise ValueError("invalid status")
        iid = _iid(installation_id)

        def fn(db):
            self._require(db, iid)
            row = db.execute("SELECT revoked_by FROM tenants WHERE installation_id=?",
                             (iid,)).fetchone()
            if row["revoked_by"] == HUMAN and status != REVOKED:
                self._audit(db, iid, actor, "reactivation_refused")
                return False
            revoked_by = (HUMAN if by == HUMAN else row["revoked_by"] or "github") \
                if status == REVOKED else row["revoked_by"]
            db.execute("UPDATE tenants SET status=?, revoked_by=?, updated=? "
                       "WHERE installation_id=?", (status, revoked_by, self.clock(), iid))
            if status == REVOKED:
                db.execute("DELETE FROM repositories WHERE installation_id=?", (iid,))
            self._audit(db, iid, actor, f"status_{status}", by=by)
            return True
        return self._tx(fn)

    def disconnect(self, installation_id, actor="human", state_root: str | None = None,
                   purge: bool = False) -> None:
        """Revoke a tenant: no token can be minted for it again until the
        customer reconnects. With ``purge`` its private state directory
        (ledger, memory, missions) is deleted; the audit trail is kept."""
        iid = _iid(installation_id)
        self.set_status(iid, REVOKED, actor=actor, by=HUMAN)
        if purge and state_root:
            path = tenant_dir(state_root, iid, create=False)
            if path.exists():
                shutil.rmtree(path)
            self._tx(lambda db: self._audit(db, iid, actor, "state_purged"))

    @staticmethod
    def _require(db, iid):
        if db.execute("SELECT 1 FROM tenants WHERE installation_id=?", (iid,)).fetchone() is None:
            raise TenantError("unknown installation")

    # -- queries ---------------------------------------------------------
    def tenant(self, installation_id) -> Tenant | None:
        iid = _iid(installation_id)
        with self._lock:
            row = self.db.execute("SELECT * FROM tenants WHERE installation_id=?",
                                  (iid,)).fetchone()
            if row is None:
                return None
            repos = tuple(r[0] for r in self.db.execute(
                "SELECT full_name FROM repositories WHERE installation_id=? ORDER BY full_name",
                (iid,)))
        return Tenant(row["installation_id"], row["account_login"], row["account_type"],
                      row["status"], repos, row["revoked_by"])

    def tenants(self) -> list[Tenant]:
        with self._lock:
            ids = [r[0] for r in self.db.execute(
                "SELECT installation_id FROM tenants ORDER BY installation_id")]
        return [self.tenant(i) for i in ids]

    def authorise(self, installation_id, repository: str) -> Tenant:
        """The tenant, if and only if it is active and authorised this repository."""
        tenant = self.tenant(installation_id)
        if tenant is None or not tenant.active:
            raise TenantError("installation is not connected")
        if _repo(repository) not in tenant.repositories:
            raise TenantError("repository not authorised by this installation")
        return tenant

    def installation_for(self, repository: str) -> int:
        """The one active installation that authorised ``repository``."""
        name = _repo(repository)
        with self._lock:
            rows = self.db.execute(
                "SELECT r.installation_id FROM repositories r JOIN tenants t USING "
                "(installation_id) WHERE r.full_name=? AND t.status=?", (name, ACTIVE)).fetchall()
        if len(rows) != 1:
            raise TenantError("repository is not authorised by exactly one connected installation")
        return rows[0][0]

    def _revoked_at(self, iid: int) -> float:
        with self._lock:
            row = self.db.execute("SELECT max(ts) FROM tenant_audit WHERE installation_id=? AND "
                                  "action='status_revoked'", (iid,)).fetchone()
        return row[0] or 0.0

    def audit(self, installation_id) -> list[dict]:
        iid = _iid(installation_id)
        with self._lock:
            rows = self.db.execute("SELECT ts, actor, action, detail FROM tenant_audit "
                                   "WHERE installation_id=? ORDER BY seq", (iid,)).fetchall()
        return [{"ts": r["ts"], "actor": r["actor"], "action": r["action"],
                 "detail": json.loads(r["detail"])} for r in rows]

    # -- GitHub as source of truth ---------------------------------------
    def apply_webhook(self, event_type: str, payload: dict) -> str | None:
        """Apply an installation lifecycle delivery. The caller has already
        verified its signature. Returns the action applied, or None."""
        action = payload.get("action")
        inst = payload.get("installation") or {}
        if not inst.get("id"):
            return None
        iid = _iid(inst["id"])
        account = inst.get("account") or {}
        if event_type == "installation":
            if action == "created":
                # A new installation is the customer's own explicit reconnect,
                # but a redelivered old "created" must not undo a person's
                # disconnect: the installation has to be newer than it.
                known = self.tenant(iid)
                if known and known.revoked_by == HUMAN:
                    made = _timestamp(inst.get("created_at"))
                    if made is None or made <= self._revoked_at(iid):
                        self._tx(lambda db: self._audit(db, iid, "github",
                                                        "reactivation_refused"))
                        return None
                self.connect(iid, account.get("login"), account.get("type"),
                             [r.get("full_name") for r in payload.get("repositories") or []],
                             reconnect=True)
            elif action == "deleted" and self.tenant(iid):
                self.set_status(iid, REVOKED)
            elif action == "suspend" and self.tenant(iid):
                self.set_status(iid, SUSPENDED)
            elif action == "unsuspend" and self.tenant(iid):
                self.set_status(iid, ACTIVE)
            else:
                return None
            return f"installation.{action}"
        if event_type == "installation_repositories" and self.tenant(iid):
            added = [r.get("full_name") for r in payload.get("repositories_added") or []]
            removed = [r.get("full_name") for r in payload.get("repositories_removed") or []]
            if added:
                self.add_repositories(iid, added)
            if removed:
                self.remove_repositories(iid, removed)
            return f"installation_repositories.{action}"
        return None

    def reconnect(self, app: GitHubApp, installation_id, actor: str = "human") -> Tenant:
        """A person's explicit decision to lift their own disconnect. The
        repositories are re-read from GitHub, never restored from the past."""
        iid = _iid(installation_id)
        inst = next((i for i in app.all_installations() if int(i.get("id", 0)) == iid), None)
        if inst is None or inst.get("suspended_at"):
            raise TenantError("installation is not available on GitHub")
        account = inst.get("account") or {}
        names = [r["full_name"] for r in app.installation_repositories(inst)]
        return self.connect(iid, account.get("login"), account.get("type"), names,
                            actor=actor, reconnect=True)

    def sync(self, app: GitHubApp) -> dict:
        """Reconcile with GitHub: discover every installation and the
        repositories each customer authorised. Installations that disappeared
        are revoked. Returns counts only."""
        seen, repos = set(), 0
        for inst in app.all_installations():
            iid = _iid(inst["id"])
            seen.add(iid)
            account = inst.get("account") or {}
            if inst.get("suspended_at"):
                if self.tenant(iid):
                    self.set_status(iid, SUSPENDED, actor="sync")
                continue
            known = self.tenant(iid)
            if known and known.revoked_by == HUMAN:
                continue  # disconnected by a person; only a reconnect lifts it
            names = [r["full_name"] for r in app.installation_repositories(inst)]
            repos += len(names)
            self.connect(iid, account.get("login"), account.get("type"), names, actor="sync")
        revoked = 0
        for t in self.tenants():
            if t.installation_id not in seen and t.status != REVOKED:
                self.set_status(t.installation_id, REVOKED, actor="sync")
                revoked += 1
        return {"installations": len(seen), "repositories": repos, "revoked": revoked}


def _timestamp(value) -> float | None:
    """GitHub sends installation times as ISO 8601 or epoch seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def tenant_dir(state_root: str, installation_id, create: bool = True) -> Path:
    """Private state directory of one tenant, named by installation id only."""
    path = Path(state_root).resolve() / "tenants" / str(_iid(installation_id))
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def tenant_paths(state_root: str, installation_id) -> dict[str, str]:
    base = tenant_dir(state_root, installation_id)
    return {name: str(base / f"{name}.db") for name in ("ledger", "memory", "missions")}


class TenantStores:
    """One runtime ``Store`` per (tenant, repository), each in the tenant's
    own directory. Pass ``stores.get`` as ``EventReceiver(store_for=...)``."""

    def __init__(self, state_root: str):
        self.root, self._open, self._lock = state_root, {}, threading.Lock()

    def get(self, installation_id, repository: str):
        from .store import Store
        key = (_iid(installation_id), _repo(repository))
        with self._lock:
            if key not in self._open:
                digest = hashlib.sha256(key[1].encode()).hexdigest()[:24]
                path = tenant_dir(self.root, key[0]) / f"ledger-{digest}.db"
                self._open[key] = Store(str(path))
            return self._open[key]


class CredentialBroker:
    """The only place tokens for customer repositories are minted.

    Each call checks the registry first, so a removed repository or a
    disconnected customer gets nothing even if GitHub would still answer."""

    CACHE_SECONDS = 60.0

    def __init__(self, app: GitHubApp, registry: TenantRegistry, clock=time.time):
        self.app, self.registry, self.clock = app, registry, clock
        self._cache: tuple[float, list[dict]] | None = None

    def __repr__(self):
        return "CredentialBroker(<redacted>)"

    def _installation(self, iid: int) -> dict:
        # The registry is checked on every call; only GitHub's installation
        # list is cached briefly, so many tenants don't page it per token.
        now = self.clock()
        if self._cache is None or now - self._cache[0] > self.CACHE_SECONDS:
            self._cache = (now, self.app.all_installations())
        for inst in self._cache[1]:
            if int(inst.get("id", 0)) == iid:
                return inst
        raise TenantError("installation no longer exists")

    def reader(self, installation_id, repository: str) -> InstallationClient:
        tenant = self.registry.authorise(installation_id, repository)
        return self.app.readonly_token(self._installation(tenant.installation_id), repository)

    def writer(self, installation_id, repository: str, merge_base: str | None = None):
        """Not enabled: writes to a customer repository go through the
        reviewed execution path, which is not built yet. Fails closed."""
        self.registry.authorise(installation_id, repository)
        raise TenantError("writes to customer repositories are not enabled")


def registry_from_env(env=os.environ) -> TenantRegistry:
    root = env.get("LEDGERSLAB_TENANT_ROOT") or ".ledgerslab"
    Path(root).mkdir(parents=True, exist_ok=True, mode=0o700)
    return TenantRegistry(str(Path(root) / "tenants.db"))


__all__ = ["ACTIVE", "SUSPENDED", "REVOKED", "Tenant", "TenantError", "TenantRegistry",
           "CredentialBroker", "tenant_dir", "tenant_paths", "registry_from_env",
           "AppAuthError"]
