"""Server side of the Control Tower's administrator control centre.

The dashboard edits the persistent local control store. When configured, each
new version is also published as a signed record on the control issue, which
hosted GitHub Actions runners read; the dashboard shows whether that
publication was confirmed. Spend figures come from the runtime ledger,
opened read-only, and are labelled actual, estimated, reserved or
unavailable. Credentials never reach the browser.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from .control import (WINDOWS, ControlError, ControlUnavailable, LocalControlStore,
                      configured_repos, control_comment, project_of, window_start)

HEARTBEAT_TTL = 90
MAX_FAILURES, FAILURE_WINDOW = 8, 300


class AdminAuth:
    """Administrator token check: compares the SHA-256 of the presented
    token with the configured digest in constant time; throttles failures."""

    def __init__(self, token_sha256: str | None, clock=time.time):
        digest = (token_sha256 or "").strip().lower()
        self.digest = digest if len(digest) == 64 and all(c in "0123456789abcdef"
                                                          for c in digest) else None
        self.clock = clock
        self._failures: list[float] = []
        self._lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return self.digest is not None

    def check(self, token: str | None) -> str:
        """'ok', 'denied', 'locked' or 'unconfigured'."""
        if not self.configured:
            return "unconfigured"
        now = self.clock()
        with self._lock:
            self._failures = [t for t in self._failures if now - t < FAILURE_WINDOW]
            if len(self._failures) >= MAX_FAILURES:
                return "locked"
            presented = hashlib.sha256((token or "").encode()).hexdigest()
            if token and hmac.compare_digest(presented, self.digest):
                return "ok"
            self._failures.append(now)
            return "denied"


class Publisher:
    """Posts signed control records to the control issue with an
    administrator token held only by the dashboard server."""

    def __init__(self, transport, repository: str, issue: int, key: bytes, token: str):
        self.transport, self.repository, self.issue = transport, repository, issue
        self.key, self._token = key, token

    def __repr__(self):
        return "Publisher(<redacted>)"

    def publish(self, state: dict, version: int, reason: str) -> None:
        body = json.dumps({"body": control_comment(state, version, self.key, reason)}).encode()
        status, _ = self.transport(
            "POST", f"https://api.github.com/repos/{self.repository}/issues/{self.issue}/comments",
            {"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ledgerslab-control",
             "Content-Type": "application/json"}, body, 30.0)
        if status >= 300:
            raise RuntimeError(f"GitHub returned HTTP {status}")


class ControlCentre:
    def __init__(self, store: LocalControlStore, ledger_path: str | None, auth: AdminAuth,
                 repos: dict[str, str] | None = None, publisher: Publisher | None = None,
                 clock=time.time, known_models=()):
        self.store, self.auth, self.publisher, self.clock = store, auth, publisher, clock
        self.ledger = Path(ledger_path).resolve() if ledger_path else None
        self.repos = repos if repos is not None else configured_repos()
        self.known_models = tuple(known_models)
        self.publication = {"status": "not configured" if publisher is None else "unknown",
                            "version": None, "at": None, "error": None}
        self._lock = threading.Lock()
        version, state = store.current()
        # Only republish a state an administrator actually set: a fresh store
        # must never overwrite the controls runners already follow.
        if publisher is not None and version > 1:
            self._publish(version, state, "dashboard start: current state")

    # -- changes ------------------------------------------------------------
    def change(self, change: dict, reason: str, expected_version, actor: str = "administrator"):
        if expected_version is not None and not isinstance(expected_version, int):
            raise ControlError("expected_version must be an integer")
        with self._lock:
            version = self.store.update(change, actor, reason, expected_version)
            current_version, state = self.store.current()
            self._publish(current_version, state, reason)
        return {"version": version, "publication": dict(self.publication)}

    def _publish(self, version: int, state: dict, reason: str) -> None:
        if self.publisher is None:
            return
        try:
            self.publisher.publish(state, version, reason)
            self.publication = {"status": "confirmed", "version": version, "at": self.clock(),
                                "error": None}
        except Exception as exc:
            self.publication = {"status": "failed", "version": version, "at": self.clock(),
                                "error": type(exc).__name__}

    # -- view ---------------------------------------------------------------
    def retry_publication(self) -> None:
        """Republish the current version if its publication is not confirmed
        (at most every 30 seconds), so a transient failure does not leave
        hosted runners on an older state."""
        if self.publisher is None:
            return
        with self._lock:
            version, state = self.store.current()
            pub = self.publication
            if pub["status"] == "confirmed" and pub["version"] == version:
                return
            if pub["at"] is not None and self.clock() - pub["at"] < 30:
                return
            self._publish(version, state, "republish current state")

    def view(self) -> dict:
        now = self.clock()
        try:
            self.retry_publication()
        except ControlUnavailable:
            pass
        try:
            version, state = self.store.current()
            control = {"status": "verified", "version": version, "state": state}
        except ControlUnavailable:
            control = {"status": "unverifiable", "version": None, "state": None}
        ledger = self._ledger(now, control.get("state"))
        return {"observed_at": now, "control": control, "publication": dict(self.publication),
                "history": self.store.history(100),
                "cancellations": self.store.cancellations(),
                "alerts": self.store.alerts(), "ledger": ledger,
                "projects": sorted(self.repos), "known_models": sorted(
                    set(self.known_models) | set((control.get("state") or {}).get("models", {}))),
                "status": self._status(control, ledger)}

    @staticmethod
    def _status(control, ledger) -> dict:
        s = control.get("state")
        if s is None:
            return {"level": "critical", "label": "Controls unverifiable: execution fails closed"}
        if s["master_stop"]:
            return {"level": "critical", "label": "Master kill switch ON: all development stopped"}
        if s["llm_stop"]:
            return {"level": "serious", "label": "All LLM execution disabled"}
        paused = [k for k, v in s["projects"].items() if v["paused"]] + \
                 [k for k, v in s["agents"].items() if v["paused"]]
        if paused:
            return {"level": "warning", "label": f"Running with {len(paused)} paused scope(s)"}
        return {"level": "good", "label": "Running under administrator controls"}

    def _ledger(self, now, state) -> dict:
        empty = {"status": "unavailable", "windows": None, "budgets": [], "models": [],
                 "agents": [], "projects": [], "hourly": [], "tasks": None}
        if self.ledger is None or not self.ledger.is_file():
            return empty
        try:
            with closing(sqlite3.connect(self.ledger.as_uri() + "?mode=ro", uri=True,
                                         timeout=3)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if not {"spend", "tasks"} <= tables:
                    return empty
                return self._summarise(db, tables, now, state)
        except sqlite3.Error:
            return empty

    def _summarise(self, db, tables, now, state) -> dict:
        attributed = {"invocations", "worker_runs"} <= tables
        tagged = "spend_attribution" in tables
        join = ((" LEFT JOIN spend_attribution a ON a.spend_id=s.id" if tagged else "")
                + (" LEFT JOIN invocations i ON i.spend_id=s.id"
                   " LEFT JOIN worker_runs w ON w.id=i.worker_run_id" if attributed else ""))
        agent = ("COALESCE(a.agent, w.agent_id)" if tagged else "w.agent_id") if attributed else (
            "a.agent" if tagged else "NULL")
        fn = ("COALESCE(a.function, w.function)" if tagged else "w.function") if attributed else (
            "a.function" if tagged else "NULL")
        cols = (f"{agent} AS agent, {fn} AS function, "
                + ("i.duration_seconds AS dur, i.status AS istatus" if attributed
                   else "NULL AS dur, NULL AS istatus"))
        month = window_start("month", now)
        since = min(month, now - 48 * 3600, window_start("week", now))
        rows = [dict(r) for r in db.execute(
            f"SELECT s.id, s.ts, s.provider, s.model, s.task, s.status, s.reserved_usd,"
            f" s.actual_usd, s.input_tokens, s.output_tokens, {cols} FROM spend s{join}"
            f" WHERE s.ts>=? ORDER BY s.ts", (since,))]
        for r in rows:
            r["project"] = project_of(r["task"], self.repos)
            r["model_id"] = f"{r['provider']}/{r['model']}"

        def money(subset):
            actual = sum(r["actual_usd"] for r in subset
                         if r["status"] == "settled" and r["actual_usd"] is not None
                         and r["input_tokens"] is not None)
            estimated = sum((r["actual_usd"] if r["actual_usd"] is not None else
                             r["reserved_usd"] or 0) for r in subset
                            if r["status"] == "settled" and r["input_tokens"] is None)
            reserved = sum(r["reserved_usd"] or 0 for r in subset if r["status"] == "reserved")
            unpriced = sum(1 for r in subset if r["status"] == "settled"
                           and r["actual_usd"] is None and r["reserved_usd"] is None)
            tin = [r["input_tokens"] for r in subset if r["input_tokens"] is not None]
            tout = [r["output_tokens"] for r in subset if r["output_tokens"] is not None]
            return {"actual_usd": round(actual, 6), "estimated_usd": round(estimated, 6),
                    "reserved_usd": round(reserved, 6),
                    "committed_usd": round(actual + estimated + reserved, 6),
                    "unpriced_calls": unpriced, "calls": len(subset),
                    "input_tokens": sum(tin) if tin else None,
                    "output_tokens": sum(tout) if tout else None}

        windows = {w: money([r for r in rows if r["ts"] >= window_start(w, now)])
                   for w in WINDOWS}
        budgets = []
        for scope, limits in ((state or {}).get("budgets") or {}).items():
            kind, _, name = scope.partition(":")
            for window, limit in limits.items():
                subset = [r for r in rows if r["ts"] >= window_start(window, now) and (
                    kind == "overall" or (kind == "provider" and r["provider"] == name)
                    or (kind == "model" and r["model_id"] == name)
                    or (kind == "project" and r["project"] == name)
                    or (kind == "agent" and r["agent"] == name)
                    or (kind == "function" and _function(r["function"]) == name))]
                m = money(subset)
                budgets.append({"scope": scope, "window": window, "limit_usd": limit,
                                **m, "remaining_usd": round(limit - m["committed_usd"], 6),
                                "utilisation": round(m["committed_usd"] / limit, 4)
                                if limit else None})
        week = [r for r in rows if r["ts"] >= window_start("week", now)]
        models = []
        for model_id in sorted({r["model_id"] for r in week}):
            subset = [r for r in week if r["model_id"] == model_id]
            durs = sorted(r["dur"] for r in subset if r["dur"] is not None)
            errors = sum(1 for r in subset if r["istatus"] not in (None, "success"))
            models.append({"model": model_id, **money(subset),
                           "error_rate": round(errors / len(subset), 4) if subset else None,
                           "p50_seconds": durs[len(durs) // 2] if durs else None})
        hourly = []
        for h in range(47, -1, -1):
            start = window_start("hour", now) - h * 3600
            subset = [r for r in rows if start <= r["ts"] < start + 3600]
            hourly.append({"start": start, **money(subset)})
        projects = [{"project": p, **money([r for r in week if r["project"] == p])}
                    for p in sorted(self.repos)]
        return {"status": "connected", "windows": windows, "budgets": budgets,
                "models": models, "hourly": hourly, "projects": projects,
                "agents": self._agents(db, tables, now, state, week, money),
                "tasks": self._tasks(db)}

    def _agents(self, db, tables, now, state, week, money):
        if "worker_runs" not in tables:
            return []
        runs = [dict(r) for r in db.execute(
            "SELECT agent_id, function, provider, model, task, runner, started_at, finished_at,"
            " heartbeat_at, outcome FROM worker_runs ORDER BY started_at DESC LIMIT 2000")]
        paused = {k for k, v in ((state or {}).get("agents") or {}).items() if v["paused"]}
        out = {}
        for r in runs:
            a = out.setdefault(r["agent_id"], {
                "agent": r["agent_id"], "model": f"{r['provider']}/{r['model']}",
                "function": _function(r["function"]), "runner": r["runner"],
                "task": None, "project": None, "heartbeat_at": r["heartbeat_at"],
                "completed": 0, "failed": 0, "status": "idle"})
            if r["finished_at"] is None and now - r["heartbeat_at"] <= HEARTBEAT_TTL \
                    and a["task"] is None:
                a.update(task=r["task"], project=project_of(r["task"], self.repos),
                         status="active")
            if r["outcome"] in ("pass", "finished", "reject"):
                a["completed"] += 1
            elif r["outcome"] not in (None,):
                a["failed"] += 1
        for name in paused:
            out.setdefault(name, {"agent": name, "model": None, "function": None,
                                  "runner": None, "task": None, "project": None,
                                  "heartbeat_at": None, "completed": 0, "failed": 0})
            out[name]["status"] = "paused"
        for a in out.values():
            if a["status"] == "active" and (state or {}).get("master_stop"):
                a["status"] = "blocked"
            a["week"] = money([r for r in week if r["agent"] == a["agent"]])
        return sorted(out.values(), key=lambda a: a["agent"])

    @staticmethod
    def _tasks(db) -> dict:
        stages = {r[0]: r[1] for r in db.execute("SELECT stage, COUNT(*) FROM tasks GROUP BY stage")}
        completed = stages.get("done", 0) + stages.get("merge:ready", 0)
        # All-time spend over all-time completions, failures and reviews included.
        spent = db.execute("SELECT COALESCE(SUM(CASE WHEN status='settled' THEN"
                           " COALESCE(actual_usd, reserved_usd, 0) WHEN status='reserved' THEN"
                           " COALESCE(reserved_usd, 0) ELSE 0 END), 0) FROM spend").fetchone()[0]
        return {"by_stage": stages, "completed_or_merge_ready": completed,
                "cost_per_completed_task_usd": round(spent / completed, 6) if completed else None}


def _function(name):
    return {"ready": "build", "review:1": "improve", "review:2": "verify"}.get(name, name)
