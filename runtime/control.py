"""Administrator control plane: kill switches, model registry and budgets.

The control state is a versioned JSON document. Every change is a new
version with an actor and a reason, so the history is an append-only audit
trail. The runtime enforces the current version at three points:

  - ``Dispatcher`` (before a peer claims work): master stop, project pauses
    and agent pauses;
  - ``Budget.reserve`` (before every paid model request, inside the same
    SQLite write transaction as the reservation): master stop, the all-LLM
    switch, per-model enablement and function assignment, project and agent
    pauses, per-request and per-task caps and windowed budgets for the
    overall total, providers, models, projects, agents and functions;
  - running workers: a refused request raises ``ControlBlocked``; the
    dispatcher releases the lease without consuming a retry attempt, so
    retries and restarts cannot get around a switch.

Sources of control state (first configured wins):
  LEDGERSLAB_CONTROL_DB        local SQLite file shared with the dashboard
  LEDGERSLAB_CONTROL_ISSUE     signed records posted by a trusted administrator
                               on a GitHub issue (read by hosted runners)
If LEDGERSLAB_CONTROL_REQUIRED=true and no source can be read, everything
fails closed.

External provider limits (for example the OpenRouter key's own cap) are not
changed here and remain the outer bound.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from .budget import BudgetRefused

FUNCTIONS = ("build", "improve", "verify")
# The red team is a read-only check before verification: switches and budgets
# on function:verify cover it too.
FUNCTION_OF_STAGE = {"ready": "build", "review:1": "improve", "redteam": "verify",
                     "review:2": "verify"}
WINDOWS = ("hour", "day", "week", "month")
SCOPE = re.compile(r"(overall|provider:[\w.-]{1,60}|model:[\w./:@+-]{1,200}|project:[\w.-]{1,60}"
                   r"|agent:[\w.:-]{1,80}|function:(?:build|improve|verify))")
MODEL_ID = re.compile(r"[\w.-]{1,60}/[\w./:@+-]{1,200}")
NAME = re.compile(r"[\w.:-]{1,80}")
MARKER = re.compile(r"<!-- ledgerslab-control (\{.*?\}) -->", re.S)
ALERT_DEFAULT = [0.5, 0.8, 0.95]
CONFIRM_RESUME = "RESUME"


class ControlError(ValueError):
    """Invalid control change."""


class ControlUnavailable(RuntimeError):
    """The control state could not be read or verified: fail closed."""


class ControlBlocked(BudgetRefused):
    """Execution refused by an administrator control. Not a worker failure:
    the lease is released and no retry attempt is consumed."""

    def __init__(self, reason: str, scope: str = "global"):
        super().__init__(reason)
        self.reason, self.scope = reason, scope


def default_state() -> dict:
    return {"master_stop": False, "llm_stop": False, "unlisted_models": "deny",
            "models": {}, "projects": {}, "agents": {}, "budgets": {},
            "limits": {"per_task_usd": None, "per_request_usd": None},
            "alerts": {"thresholds": list(ALERT_DEFAULT), "hard_stop": True}}


# ------------------------------------------------------------ validation ---

def _money(value, where):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value >= 0 \
            or value > 1_000_000:
        raise ControlError(f"{where} must be a non-negative amount in USD")
    return round(float(value), 6)


def _bool(value, where):
    if not isinstance(value, bool):
        raise ControlError(f"{where} must be true or false")
    return value


def _only(obj, keys, where):
    if not isinstance(obj, dict):
        raise ControlError(f"{where} must be an object")
    extra = set(obj) - set(keys)
    if extra:
        raise ControlError(f"{where} has unknown fields: {', '.join(sorted(extra))}")


def validate(state: dict) -> dict:
    """Strictly validate and normalise a whole control state."""
    _only(state, default_state().keys(), "control state")
    out = default_state()
    out["master_stop"] = _bool(state.get("master_stop", False), "master_stop")
    out["llm_stop"] = _bool(state.get("llm_stop", False), "llm_stop")
    if state.get("unlisted_models", "deny") not in ("deny", "allow"):
        raise ControlError("unlisted_models must be deny or allow")
    out["unlisted_models"] = state.get("unlisted_models", "deny")
    for model, spec in (state.get("models") or {}).items():
        if not MODEL_ID.fullmatch(model):
            raise ControlError(f"invalid model id {model!r}")
        _only(spec, ("enabled", "functions", "fallbacks", "note"), f"model {model}")
        functions = spec.get("functions", list(FUNCTIONS))
        if not isinstance(functions, list) or set(functions) - set(FUNCTIONS):
            raise ControlError(f"model {model}: functions must be a subset of {FUNCTIONS}")
        fallbacks = spec.get("fallbacks", [])
        if not isinstance(fallbacks, list) or any(not isinstance(f, str) or
                                                  not MODEL_ID.fullmatch(f) or f == model
                                                  for f in fallbacks):
            raise ControlError(f"model {model}: invalid fallbacks")
        out["models"][model] = {"enabled": _bool(spec.get("enabled", False), f"{model}.enabled"),
                                "functions": sorted(set(functions), key=FUNCTIONS.index),
                                "fallbacks": fallbacks,
                                "note": str(spec.get("note", ""))[:200]}
    for model, spec in out["models"].items():
        unknown = [f for f in spec["fallbacks"] if f not in out["models"]]
        if unknown:
            raise ControlError(f"model {model}: fallbacks must be registered models")
    for kind in ("projects", "agents"):
        for name, spec in (state.get(kind) or {}).items():
            if not NAME.fullmatch(name):
                raise ControlError(f"invalid {kind[:-1]} name {name!r}")
            _only(spec, ("paused",), f"{kind[:-1]} {name}")
            out[kind][name] = {"paused": _bool(spec.get("paused", False), f"{name}.paused")}
    for scope, windows in (state.get("budgets") or {}).items():
        if not SCOPE.fullmatch(scope):
            raise ControlError(f"invalid budget scope {scope!r}")
        _only(windows, WINDOWS, f"budget {scope}")
        cleaned = {w: _money(windows.get(w), f"budget {scope}.{w}") for w in WINDOWS
                   if windows.get(w) is not None}
        if cleaned:
            out["budgets"][scope] = cleaned
    limits = state.get("limits") or {}
    _only(limits, ("per_task_usd", "per_request_usd"), "limits")
    out["limits"] = {k: _money(limits.get(k), k) for k in ("per_task_usd", "per_request_usd")}
    alerts = state.get("alerts") or {}
    _only(alerts, ("thresholds", "hard_stop"), "alerts")
    thresholds = alerts.get("thresholds", ALERT_DEFAULT)
    if (not isinstance(thresholds, list) or len(thresholds) > 6
            or any(isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 1
                   for t in thresholds)):
        raise ControlError("alert thresholds must be fractions between 0 and 1")
    out["alerts"] = {"thresholds": sorted({round(float(t), 4) for t in thresholds}),
                     "hard_stop": _bool(alerts.get("hard_stop", True), "alerts.hard_stop")}
    return out


# --------------------------------------------------------------- windows ---

def window_start(window: str, now: float) -> float:
    t = datetime.fromtimestamp(now, timezone.utc)
    if window == "hour":
        t = t.replace(minute=0, second=0, microsecond=0)
    elif window == "day":
        t = t.replace(hour=0, minute=0, second=0, microsecond=0)
    elif window == "week":  # ISO week, Monday 00:00 UTC
        t = (t - timedelta(days=t.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    elif window == "month":
        t = t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        raise ValueError(window)
    return t.timestamp()


def project_of(task: str | None, repos: dict[str, str]) -> str | None:
    """Task keys are ``owner/repo#N``; legacy Caliber keys are ``issue#N`` and
    ``pr#N`` (read-only reviews of PRs that close no issue)."""
    if not task:
        return None
    if task.startswith(("issue#", "pr#")):
        return "caliber"
    repo = task.split("#", 1)[0].lower()
    return next((slug for slug, r in repos.items() if r and r.lower() == repo), None)


def configured_repos(env=os.environ) -> dict[str, str]:
    out = {"ledgerslab": env.get("LEDGERSLAB_REPOSITORY") or "LedgersLabAI/ledgerslab"}
    if env.get("CALIBER_REPOSITORY"):
        out["caliber"] = env["CALIBER_REPOSITORY"]
    if env.get("ARENA_AUTHORISED") == "true" and env.get("ARENA_REPOSITORY"):
        out["arena"] = env["ARENA_REPOSITORY"]
    return out


# ----------------------------------------------------------------- store ---

CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS control_versions (
  version INTEGER PRIMARY KEY, ts REAL NOT NULL, actor TEXT NOT NULL,
  reason TEXT NOT NULL, change TEXT NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control_cancellations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, scope TEXT NOT NULL,
  task TEXT, reason TEXT NOT NULL, acknowledged_at REAL, acknowledged_by TEXT
);
CREATE TABLE IF NOT EXISTS control_alerts (
  key TEXT PRIMARY KEY, ts REAL NOT NULL, scope TEXT NOT NULL, window TEXT NOT NULL,
  threshold REAL NOT NULL, spent_usd REAL NOT NULL, limit_usd REAL NOT NULL
);
"""


class LocalControlStore:
    """Persistent, versioned control state in SQLite (survives restarts).

    Writes use BEGIN IMMEDIATE and optimistic concurrency (expected version),
    so two administrators cannot silently overwrite each other.
    """

    def __init__(self, path: str, clock=time.time):
        self.path, self.clock = path, clock
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(CONTROL_SCHEMA)
        with self._lock:
            if self.db.execute("SELECT 1 FROM control_versions LIMIT 1").fetchone() is None:
                self.db.execute("INSERT OR IGNORE INTO control_versions VALUES (1,?,?,?,?,?)",
                                (clock(), "system", "initial state", "{}",
                                 json.dumps(default_state(), sort_keys=True)))

    def current(self) -> tuple[int, dict]:
        try:
            with self._lock:
                row = self.db.execute("SELECT version, state FROM control_versions"
                                      " ORDER BY version DESC LIMIT 1").fetchone()
            return row["version"], validate(json.loads(row["state"]))
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise ControlUnavailable("control state unreadable") from exc

    def update(self, change: dict, actor: str, reason: str, expected_version: int | None) -> int:
        """Apply a validated change. Resuming anything paused requires
        ``change["confirm"] == "RESUME"``."""
        if not reason or not reason.strip():
            raise ControlError("a reason is required for every control change")
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT version, state FROM control_versions"
                                      " ORDER BY version DESC LIMIT 1").fetchone()
                version, state = row["version"], json.loads(row["state"])
                if expected_version is not None and expected_version != version:
                    raise ControlError(f"control state changed (now version {version}); "
                                       "reload and retry")
                new = apply_change(state, change)
                if new == state:
                    self.db.execute("ROLLBACK")
                    return version
                self.db.execute("INSERT INTO control_versions VALUES (?,?,?,?,?,?)",
                                (version + 1, self.clock(), actor[:80], reason.strip()[:500],
                                 json.dumps(_public_change(change), sort_keys=True),
                                 json.dumps(new, sort_keys=True)))
                for scope in stopped_scopes(state, new):
                    self.db.execute("INSERT INTO control_cancellations(ts,scope,reason)"
                                    " VALUES (?,?,?)", (self.clock(), scope, reason.strip()[:500]))
                self.db.execute("COMMIT")
                return version + 1
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def restore(self, state: dict, actor: str, reason: str) -> int:
        """Adopt a verified state (from the signed control issue) as the next
        version, without the resume confirmation: it restores, not changes."""
        state = validate(state)
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                version = self.db.execute("SELECT MAX(version) FROM control_versions").fetchone()[0]
                self.db.execute("INSERT INTO control_versions VALUES (?,?,?,?,?,?)",
                                (version + 1, self.clock(), actor[:80], reason[:500],
                                 json.dumps({"restore": True}), json.dumps(state, sort_keys=True)))
                self.db.execute("COMMIT")
                return version + 1
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def history(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT version, ts, actor, reason, change FROM control_versions"
                                   " ORDER BY version DESC LIMIT ?", (limit,)).fetchall()
        return [{"version": r["version"], "ts": r["ts"], "actor": r["actor"],
                 "reason": r["reason"], "change": json.loads(r["change"])} for r in rows]

    def cancellations(self, open_only: bool = False) -> list[dict]:
        q = "SELECT * FROM control_cancellations"
        if open_only:
            q += " WHERE acknowledged_at IS NULL"
        with self._lock:
            return [dict(r) for r in self.db.execute(q + " ORDER BY id DESC LIMIT 200")]

    def acknowledge(self, scope_matches, actor: str) -> int:
        with self._lock:
            rows = self.db.execute("SELECT id, scope FROM control_cancellations"
                                   " WHERE acknowledged_at IS NULL").fetchall()
            ids = [r["id"] for r in rows if scope_matches(r["scope"])]
            for i in ids:
                self.db.execute("UPDATE control_cancellations SET acknowledged_at=?,"
                                " acknowledged_by=? WHERE id=?", (self.clock(), actor[:80], i))
            return len(ids)

    def record_alert(self, key, scope, window, threshold, spent, limit) -> bool:
        with self._lock:
            cur = self.db.execute("INSERT OR IGNORE INTO control_alerts VALUES (?,?,?,?,?,?,?)",
                                  (key, self.clock(), scope, window, threshold, spent, limit))
            return cur.rowcount == 1

    def alerts(self, limit: int = 100) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.db.execute(
                "SELECT * FROM control_alerts ORDER BY ts DESC LIMIT ?", (limit,))]


def _public_change(change: dict) -> dict:
    return {k: v for k, v in change.items() if k != "confirm"}


def _paused(state: dict) -> set[str]:
    out = set()
    if state.get("master_stop"):
        out.add("master")
    if state.get("llm_stop"):
        out.add("llm")
    out |= {f"project:{k}" for k, v in (state.get("projects") or {}).items() if v.get("paused")}
    out |= {f"agent:{k}" for k, v in (state.get("agents") or {}).items() if v.get("paused")}
    out |= {f"model:{k}" for k, v in (state.get("models") or {}).items() if not v.get("enabled")}
    return out


def stopped_scopes(before: dict, after: dict) -> list[str]:
    return sorted(_paused(after) - _paused(before))


def apply_change(state: dict, change: dict) -> dict:
    """Changes are small and explicit; the result is validated as a whole.

    {"master_stop": bool} | {"llm_stop": bool}
    {"model": id, "enabled": bool, "functions": [...], "fallbacks": [...]}
    {"remove_model": id}
    {"project": slug, "paused": bool} | {"agent": id, "paused": bool}
    {"budget": scope, "windows": {"week": 50, ...}}   (null clears a window)
    {"limits": {"per_task_usd": .., "per_request_usd": ..}}
    {"alerts": {"thresholds": [...], "hard_stop": bool}}
    {"unlisted_models": "deny"|"allow"}
    Every change resuming something requires "confirm": "RESUME".
    """
    if not isinstance(change, dict) or not change:
        raise ControlError("empty change")
    new = copy.deepcopy(state)
    keys = set(change) - {"confirm"}
    if keys in ({"master_stop"}, {"llm_stop"}):
        (k,) = keys
        new[k] = _bool(change[k], k)
    elif "model" in keys and keys <= {"model", "enabled", "functions", "fallbacks", "note"}:
        model = change["model"]
        spec = dict(new["models"].get(model, {"enabled": False, "functions": list(FUNCTIONS),
                                              "fallbacks": []}))
        spec.update({k: change[k] for k in keys - {"model"}})
        new["models"][model] = spec
    elif keys == {"remove_model"}:
        new["models"].pop(change["remove_model"], None)
        for spec in new["models"].values():
            spec["fallbacks"] = [f for f in spec.get("fallbacks", []) if f != change["remove_model"]]
    elif keys in ({"project", "paused"}, {"agent", "paused"}):
        kind = "projects" if "project" in keys else "agents"
        name = change["project" if kind == "projects" else "agent"]
        new[kind][name] = {"paused": _bool(change["paused"], "paused")}
    elif keys == {"budget", "windows"}:
        scope, windows = change["budget"], change["windows"]
        if not isinstance(windows, dict):
            raise ControlError("windows must be an object")
        merged = dict(new["budgets"].get(scope, {}))
        merged.update(windows)
        new["budgets"][scope] = {k: v for k, v in merged.items() if v is not None}
        if not new["budgets"][scope]:
            new["budgets"].pop(scope)
    elif keys == {"limits"}:
        new["limits"] = {**new["limits"], **change["limits"]}
    elif keys == {"alerts"}:
        new["alerts"] = {**new["alerts"], **change["alerts"]}
    elif keys == {"unlisted_models"}:
        new["unlisted_models"] = change["unlisted_models"]
    else:
        raise ControlError("unrecognised control change")
    new = validate(new)
    resumed = _paused(validate(state)) - _paused(new)
    loosened = ((new["unlisted_models"] == "allow" and state.get("unlisted_models") != "allow")
                or (not new["alerts"]["hard_stop"]
                    and (state.get("alerts") or {}).get("hard_stop", True)))
    if (resumed or loosened) and change.get("confirm") != CONFIRM_RESUME:
        raise ControlError("resuming requires explicit administrator confirmation "
                           f'("confirm": "{CONFIRM_RESUME}")')
    return new


# ----------------------------------------------------- GitHub-backed source ---

def sign(state: dict, version: int, key: bytes, issued_at: float) -> str:
    # The issue time is signed, so a re-posted old record keeps its old time
    # and cannot become the newest one (replay of an earlier "running" state).
    body = json.dumps({"version": version, "state": state, "issued_at": issued_at},
                      sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def control_comment(state: dict, version: int, key: bytes, reason: str,
                    issued_at: float | None = None) -> str:
    issued_at = round(time.time() if issued_at is None else issued_at, 6)
    record = {"version": version, "state": state, "issued_at": issued_at,
              "sig": sign(state, version, key, issued_at)}
    return (f"Control change v{version}: {reason[:200]}\n\n"
            f"<!-- ledgerslab-control {json.dumps(record, sort_keys=True)} -->")


def utc_timestamp(text: str) -> float:
    """UTC ISO timestamp to epoch seconds."""
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


class GitHubControlSource:
    """Reads the latest signed control record from comments on one issue.

    Only comments by trusted numeric user ids with a valid HMAC count, so
    the agents' App (which can comment) cannot forge or relax controls. The
    issue must be locked (only collaborators can comment), and every page of
    comments must be read: if the page limit is reached the source fails
    closed rather than miss a newer record. The record with the newest
    *signed* issue time wins: a rebuilt dashboard store (whose version numbers
    restart) still takes effect, and re-posting an old signed record cannot
    replace a newer one. The record is cached for ``ttl`` seconds; if
    it cannot be refreshed within ``max_age`` seconds the source fails closed.
    """
    MAX_PAGES = 20

    def __init__(self, reader, repository: str, issue: int, trusted_ids: set[int], key: bytes,
                 ttl: float = 30, max_age: float = 120, clock=time.time):
        if not key or len(key) < 32:
            raise ControlUnavailable("control signing key must be at least 32 bytes")
        if not trusted_ids:
            raise ControlUnavailable("no trusted administrator ids configured")
        self.reader, self.repository, self.issue = reader, repository, issue
        self.trusted, self.key, self.ttl, self.max_age, self.clock = (
            trusted_ids, key, ttl, max_age, clock)
        self._cached: tuple[float, int, dict] | None = None
        self._lock = threading.Lock()

    def _fetch(self) -> tuple[int, dict]:
        issue = self.reader.get(f"/repos/{self.repository}/issues/{self.issue}") or {}
        if issue.get("locked") is not True:
            raise ControlUnavailable("control issue must be locked to collaborators")
        best = None
        page = 1
        while True:
            if page > self.MAX_PAGES:
                raise ControlUnavailable("control issue has too many comments to verify; "
                                         "start a new locked control issue")
            items = self.reader.get(f"/repos/{self.repository}/issues/{self.issue}/comments"
                                    f"?per_page=100&page={page}") or []
            for c in items:
                if (c.get("user") or {}).get("id") not in self.trusted:
                    continue
                for m in MARKER.finditer(c.get("body") or ""):
                    try:
                        rec = json.loads(m.group(1))
                        version, state = int(rec["version"]), validate(rec["state"])
                        issued_at = float(rec["issued_at"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    if not hmac.compare_digest(str(rec.get("sig", "")),
                                               sign(state, version, self.key, issued_at)):
                        continue
                    order = (issued_at, version)
                    if best is None or order > best[0]:
                        best = (order, version, state)
            if len(items) < 100:
                break
            page += 1
        if best is None:
            raise ControlUnavailable("no signed control record from a trusted administrator")
        return best[1], best[2]

    def current(self) -> tuple[int, dict]:
        now = self.clock()
        with self._lock:
            if self._cached and now - self._cached[0] < self.ttl:
                return self._cached[1], self._cached[2]
            try:
                version, state = self._fetch()
            except ControlUnavailable:
                raise
            except Exception as exc:
                if self._cached and now - self._cached[0] < self.max_age:
                    return self._cached[1], self._cached[2]
                raise ControlUnavailable("control state could not be refreshed") from exc
            self._cached = (now, version, state)
            return version, state


class FailClosed:
    """Used when controls are required but no source is configured."""

    def __init__(self, reason: str):
        self.reason = reason

    def current(self):
        raise ControlUnavailable(self.reason)


# ------------------------------------------------------------ enforcement ---

class ControlGate:
    """Runtime enforcement of the current control state."""

    def __init__(self, source, repos: dict[str, str] | None = None, alerts_sink=None):
        self.source = source
        self.repos = repos if repos is not None else configured_repos()
        self.alerts_sink = alerts_sink

    def state(self) -> tuple[int, dict]:
        try:
            return self.source.current()
        except ControlUnavailable:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            raise ControlUnavailable("control state unreadable") from exc

    # -- execution (dispatcher) --
    def execution_block(self, project: str | None = None, agent: str | None = None) -> str | None:
        """Reason execution is blocked, or None. Unreadable state blocks."""
        try:
            _, s = self.state()
        except ControlUnavailable as exc:
            return f"controls unavailable: {exc}"
        if s["master_stop"]:
            return "master kill switch is on"
        if project and s["projects"].get(project, {}).get("paused"):
            return f"project {project} is paused"
        if agent and s["agents"].get(agent, {}).get("paused"):
            return f"agent {agent} is paused"
        return None

    def task_blocked(self, key: str) -> bool:
        return self.execution_block(project_of(key, self.repos)) is not None

    def request_block(self, provider: str, model: str, function: str | None = None,
                      task: str | None = None, agent: str | None = None) -> str | None:
        """Reason a request would be refused by a switch or the model
        registry (budgets are checked at reservation), or None."""
        try:
            self.check_request(None, provider, model, task, None, agent, function, 0,
                               budgets=False)
        except ControlBlocked as exc:
            return exc.reason
        return None

    # -- paid requests (inside the budget transaction) --
    def check_request(self, db, provider: str, model: str, task: str | None,
                      estimate: float | None, agent: str | None, function: str | None,
                      now: float, budgets: bool = True) -> None:
        try:
            _, s = self.state()
        except ControlUnavailable as exc:
            raise ControlBlocked(f"controls unavailable: {exc}") from None
        project = project_of(task, self.repos)
        block = None
        if s["master_stop"]:
            block = ("master kill switch is on", "master")
        elif s["llm_stop"]:
            block = ("all LLM execution is disabled", "llm")
        elif project and s["projects"].get(project, {}).get("paused"):
            block = (f"project {project} is paused", f"project:{project}")
        elif agent and s["agents"].get(agent, {}).get("paused"):
            block = (f"agent {agent} is paused", f"agent:{agent}")
        if block:
            raise ControlBlocked(*block)
        model_id = f"{provider}/{model}"
        spec = s["models"].get(model_id)
        if spec is None:
            if s["unlisted_models"] != "allow":
                raise ControlBlocked(f"model {model_id} is not registered", f"model:{model_id}")
        elif not spec["enabled"]:
            raise ControlBlocked(f"model {model_id} is disabled", f"model:{model_id}")
        elif function and function not in spec["functions"]:
            raise ControlBlocked(f"model {model_id} is not assigned to {function}",
                                 f"model:{model_id}")
        if not budgets:
            return
        limits = s["limits"]
        scopes = [("overall", "1=1", ()), (f"provider:{provider}", "s.provider=?", (provider,)),
                  (f"model:{model_id}", "s.provider=? AND s.model=?", (provider, model))]
        if project:
            scopes.append((f"project:{project}", None, project))
        if agent:
            scopes.append((f"agent:{agent}", "w.agent_id=?", (agent,)))
        if function:
            stages = [k for k, v in FUNCTION_OF_STAGE.items() if v == function] + [function]
            scopes.append((f"function:{function}",
                           "w.function IN (%s)" % ",".join("?" * len(stages)), tuple(stages)))
        budgeted = any(scope in s["budgets"] for scope, _, _ in scopes) or any(
            v is not None for v in limits.values())
        if budgeted and estimate is None:
            raise ControlBlocked(f"no price for {model_id}; budgets cannot be enforced",
                                 f"model:{model_id}")
        if limits["per_request_usd"] is not None and estimate > limits["per_request_usd"]:
            raise ControlBlocked("request exceeds the per-request limit", "limit:request")
        if limits["per_task_usd"] is not None and task:
            if _spent(db, "s.task=?", (task,), 0) + estimate > limits["per_task_usd"]:
                raise ControlBlocked("task would exceed the per-task limit", "limit:task")
        for scope, where, args in scopes:
            windows = s["budgets"].get(scope)
            if not windows:
                continue
            for window, limit in windows.items():
                since = window_start(window, now)
                if where is None:
                    spent = _spent_project(db, args, self.repos, since)
                else:
                    spent = _spent(db, where, args, since)
                if s["alerts"]["hard_stop"] and spent + estimate > limit:
                    raise ControlBlocked(f"{scope} {window} budget of ${limit:.2f} would be "
                                         f"exceeded", f"budget:{scope}:{window}")
                self._alerts(scope, window, spent + estimate, limit, s, now)

    def _alerts(self, scope, window, spent, limit, s, now):
        if self.alerts_sink is None or not limit:
            return
        period = int(window_start(window, now))
        for t in s["alerts"]["thresholds"]:
            if spent >= t * limit:
                self.alerts_sink(f"{scope}:{window}:{period}:{t}", scope, window, t,
                                 round(spent, 6), limit)


_SUM = ("COALESCE(SUM(CASE WHEN s.status IN ('settled','carried') THEN COALESCE(s.actual_usd, s.reserved_usd, 0)"
        " WHEN s.status='reserved' THEN COALESCE(s.reserved_usd,0) ELSE 0 END),0)")
_FROM = (" FROM spend s LEFT JOIN spend_attribution a ON a.spend_id=s.id"
         " LEFT JOIN invocations i ON i.spend_id=s.id"
         " LEFT JOIN worker_runs w ON w.id=i.worker_run_id")
_AGENT, _FUNCTION = "COALESCE(a.agent, w.agent_id)", "COALESCE(a.function, w.function)"


def _has_attribution(db) -> bool:
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {"invocations", "worker_runs", "spend_attribution"} <= tables


def _spent(db, where: str, args: tuple, since: float) -> float:
    if not _has_attribution(db):
        if "w." in where:
            return 0.0
        frm = " FROM spend s"
    else:
        frm = _FROM
        where = where.replace("w.agent_id", _AGENT).replace("w.function", _FUNCTION)
    row = db.execute(f"SELECT {_SUM}{frm} WHERE s.ts>=? AND ({where})", (since, *args)).fetchone()
    return float(row[0])


def _spent_project(db, project: str, repos: dict, since: float) -> float:
    rows = db.execute("SELECT task, " + _SUM + " FROM spend s WHERE s.ts>=? GROUP BY task",
                      (since,)).fetchall()
    return float(sum(r[1] for r in rows if project_of(r[0], repos) == project))


def gate_from_env(env=os.environ, reader=None) -> ControlGate | None:
    """The configured control gate, a fail-closed gate, or None (controls
    not configured and not required: legacy behaviour)."""
    required = env.get("LEDGERSLAB_CONTROL_REQUIRED", "").lower() == "true"
    repos = configured_repos(env)
    try:
        if env.get("LEDGERSLAB_CONTROL_DB"):
            store = LocalControlStore(env["LEDGERSLAB_CONTROL_DB"])
            return ControlGate(store, repos, store.record_alert)
        if env.get("LEDGERSLAB_CONTROL_ISSUE"):
            from .github_app import InstallationClient
            from .providers import urllib_transport
            ids = {int(x) for x in re.findall(r"\d+", env.get("LEDGERSLAB_CONTROL_TRUSTED_IDS", ""))}
            source = GitHubControlSource(
                reader or InstallationClient(env.get("GITHUB_TOKEN", ""), {}, urllib_transport),
                env.get("LEDGERSLAB_CONTROL_REPOSITORY") or repos["ledgerslab"],
                int(env["LEDGERSLAB_CONTROL_ISSUE"]), ids,
                env.get("LEDGERSLAB_CONTROL_KEY", "").encode())
            return ControlGate(source, repos)
    except (ControlUnavailable, ValueError, sqlite3.Error) as exc:
        return ControlGate(FailClosed(f"control source misconfigured: {type(exc).__name__}"),
                           repos)
    if required:
        return ControlGate(FailClosed("controls are required but no source is configured"), repos)
    return None
