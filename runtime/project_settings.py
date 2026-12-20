"""Projects: the connected repositories the agents may work on, and how.

A project is a repository a customer authorised when installing the Ledger's
Lab GitHub App (``tenancy``). Its settings say how the agents work there: the
branch they open pull requests against, a weekly budget, and whether the
project is enabled or paused. Only the operator changes them, from Quadrahelm;
the runtime never creates or edits a project by itself.

Settings live in the tenant's own directory, so two customers never share a
database. Every change is kept in an append-only history (who, when, before,
after); database triggers refuse updates and deletes to it.

Some things are not settings: production merges are always a person's, the
branch must be protected with required checks before any write (``repo_profile``
reports that as a governance gap), and no agent makes a payment.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path

from .tenancy import TenantError, _iid, _repo, tenant_dir

BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,100}")
MAX_WEEKLY_USD = 1000.0
FIELDS = ("base_branch", "test_command", "weekly_usd", "enabled", "paused", "propose_tasks")
DEFAULTS = {"base_branch": None, "test_command": None, "weekly_usd": None, "enabled": False, "paused": False,
            "propose_tasks": False}


class SettingsError(ValueError):
    """A setting the operator sent is not acceptable; the message says why."""


def validate(changes: dict) -> dict:
    """Only known fields, each checked. Nothing falls back to a made-up value:
    a missing budget stays missing, and a project without one cannot start."""
    out = {}
    for key, value in (changes or {}).items():
        if key not in FIELDS:
            raise SettingsError(f"unknown setting: {key}")
        if key == "base_branch":
            if value in (None, ""):
                out[key] = None
                continue
            value = str(value).strip()
            if not BRANCH.fullmatch(value) or ".." in value or value.startswith("/"):
                raise SettingsError("branch name is not valid")
            if value.lower() == "staging":
                raise SettingsError("agents never merge, so they can't target a branch named staging")
            out[key] = value
        elif key == "test_command":
            if value in (None, ""):
                out[key] = None
                continue
            value = str(value).strip()
            if len(value) > 300 or "\n" in value or "\r" in value:
                raise SettingsError("test command must be one line of at most 300 characters")
            out[key] = value
        elif key == "weekly_usd":
            if value in (None, ""):
                out[key] = None
                continue
            try:
                usd = float(value)
            except (TypeError, ValueError):
                raise SettingsError("weekly budget must be a number of US dollars") from None
            if not 0 < usd <= MAX_WEEKLY_USD:
                raise SettingsError(f"weekly budget must be above 0 and at most ${MAX_WEEKLY_USD:,.0f}")
            out[key] = round(usd, 2)
        else:
            if not isinstance(value, bool):
                raise SettingsError(f"{key} must be true or false")
            out[key] = value
    return out


class ProjectSettings:
    """Settings for one tenant's projects, in that tenant's own directory."""

    def __init__(self, path: str = ":memory:", clock=time.time):
        self.clock = clock
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS projects (repository TEXT PRIMARY KEY, settings TEXT NOT NULL,
          updated REAL NOT NULL, updated_by TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS project_history (seq INTEGER PRIMARY KEY AUTOINCREMENT,
          repository TEXT NOT NULL, ts REAL NOT NULL, actor TEXT NOT NULL,
          before TEXT NOT NULL, after TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS project_history_no_u BEFORE UPDATE ON project_history
        BEGIN SELECT RAISE(ABORT, 'append-only'); END;
        CREATE TRIGGER IF NOT EXISTS project_history_no_d BEFORE DELETE ON project_history
        BEGIN SELECT RAISE(ABORT, 'append-only'); END;
        """)

    def get(self, repository: str) -> dict:
        with self._lock:
            row = self.db.execute("SELECT settings, updated, updated_by FROM projects WHERE repository=?",
                                  (_repo(repository),)).fetchone()
        out = dict(DEFAULTS)
        if row:
            out.update(json.loads(row["settings"]))
            out["updated"], out["updated_by"] = row["updated"], row["updated_by"]
        return out

    def update(self, repository: str, changes: dict, actor: str) -> dict:
        name = _repo(repository)
        clean = validate(changes)
        with self._lock:
            before = {k: v for k, v in self.get(name).items() if k in FIELDS}
            after = dict(before, **clean)
            if after == before:
                return self.get(name)
            now = self.clock()
            self.db.execute("INSERT INTO projects VALUES (?,?,?,?) ON CONFLICT(repository) DO UPDATE "
                            "SET settings=excluded.settings, updated=excluded.updated, "
                            "updated_by=excluded.updated_by",
                            (name, json.dumps(after, sort_keys=True), now, actor))
            self.db.execute("INSERT INTO project_history(repository, ts, actor, before, after) "
                            "VALUES (?,?,?,?,?)", (name, now, actor, json.dumps(before, sort_keys=True),
                                                   json.dumps(after, sort_keys=True)))
        return self.get(name)

    def history(self, repository: str) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT ts, actor, before, after FROM project_history "
                                   "WHERE repository=? ORDER BY seq", (_repo(repository),)).fetchall()
        return [{"ts": r["ts"], "actor": r["actor"], "before": json.loads(r["before"]),
                 "after": json.loads(r["after"])} for r in rows]


def ready_to_start(settings: dict) -> str | None:
    """Why a project can't start work yet, or None when it can."""
    if not settings.get("enabled"):
        return "This project isn't switched on yet. Turn it on in its settings."
    if settings.get("paused"):
        return "This project is paused."
    if not settings.get("weekly_usd"):
        return "Set this project's weekly budget first."
    return None


def settings_for(state_root: str, installation_id) -> ProjectSettings:
    path = tenant_dir(state_root, _iid(installation_id)) / "projects.db"
    return ProjectSettings(str(path))


__all__ = ["ProjectSettings", "SettingsError", "validate", "ready_to_start", "settings_for",
           "MAX_WEEKLY_USD", "FIELDS", "TenantError"]
