"""Quadrahelm: the conversational command centre over the Control Tower.

Quadrahelm adds three things to the existing Control Tower, and reuses everything
else (GitHub snapshot, runtime ledger, administrator controls):

* **Live workforce telemetry.** Every stage the runtime runs is recorded on
  its issue as a signed ``ll-pilot-v1`` journal comment (start, passed,
  rejected, released) naming the peer, vendor, stage, head and test outcome.
  Quadrahelm reads those records, the GitHub Actions jobs that execute them and
  the Tower snapshot, and turns them into a world model (projects, tasks,
  agents, pull requests and the edges between them) plus an append-only event
  history. Nothing is invented: an agent exists because a journal record or a
  ledger row names it; an animation plays because an event was observed.
* **Commands.** Text (typed or spoken) is parsed into a fixed set of intents.
  Questions are answered from the world model. Actions are executed through
  real APIs only (GitHub issue labels and issues on Ledger's Lab, and the
  existing control centre for the kill switch), are confirmed by the operator
  first, and are reported as done only after GitHub shows the change.
* **Durable event history** in a small SQLite file, deduplicated by a stable
  id per event, served incrementally and over server-sent events, so the page
  can reconnect without losing or double-counting events.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from . import evidence

log = logging.getLogger("ledgerslab.jarvis")

API = "https://api.github.com"
ENVELOPE = re.compile(r"<!-- ll-pilot-v1 ([A-Za-z0-9_-]+) ([a-f0-9]{64}) -->")
MIN_RATE_SAMPLES = 5  # below this a percentage misleads; show counts only
FUNCTIONS = {"ready": "build", "review:1": "challenge", "redteam": "redteam", "review:2": "verify"}
FUNCTION_LABEL = {"build": "Builder", "challenge": "Challenger", "redteam": "Red team", "verify": "Verifier"}
ACTIVE_WINDOW = 55 * 60          # a stage with no outcome is "working" at most this long
STALE_AFTER = 180                # seconds without a successful poll before data is stale
JOB_ISSUE = re.compile(r"\((?:issue[: ]*)?#?([1-9][0-9]{0,6})\)")
SAFE_TEXT = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
TOKEN = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{20,})")
HOLD_LABELS = ("hold", "needs-aj", "needs-human", "design:needed")
# Operator's choice of agent (Quadrahelm live map): an order preference the
# runtime applies only where the independence rules allow (live_pilot).
AGENT_LABELS = {f"{role}:{v}" for role in ("agent", "reviewer") for v in ("anthropic", "openai", "google", "xai",
                                                                     "moonshotai", "deepseek", "qwen", "mistralai")}
WRITE_LABELS = {"hold", "priority", "agent-task", "ready", "documentation"} | AGENT_LABELS
# Labels Quadrahelm may only take off: removing needs-human is the administrator
# letting a paused task continue. Quadrahelm never applies it.
REMOVE_ONLY_LABELS = {"needs-human"}
DISMISSED_KEY = "proposals.dismissed"
PROPOSAL_KIND = re.compile(r"[a-z][a-z-]{0,39}")
PROPOSAL_ISSUE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}#[1-9][0-9]{0,6}")


def _safe(value, limit=300):
    return TOKEN.sub("[redacted]", SAFE_TEXT.sub(" ", str(value or "")))[:limit]


def _iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# --------------------------------------------------------------------------
# GitHub access
# --------------------------------------------------------------------------

class PublicReader:
    """Anonymous GET client for public repositories, used only when no
    ``LEDGERSLAB_TOWER_TOKEN`` is configured. Conditional requests (ETag) do
    not count against GitHub's anonymous rate limit, so unchanged lists are
    nearly free. It refuses to spend the last few requests of the hour and
    raises instead, which the Tower shows as stale rather than wrong."""

    def __init__(self, opener=None, clock=time.time, reserve=3):
        self._opener = opener or self._urlopen
        self._cache: dict[str, tuple[str, object]] = {}
        self.remaining = None
        self.reset_at = None
        self.clock = clock
        self.reserve = reserve
        self._lock = threading.Lock()

    @staticmethod
    def _urlopen(url, headers):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers or {}), exc.read()

    def get(self, path):
        with self._lock:
            cached = self._cache.get(path)
            if (self.remaining is not None and self.remaining <= self.reserve
                    and (self.reset_at or 0) > self.clock() and cached is None):
                raise LookupError("anonymous GitHub rate limit reserve reached")
            headers = {"Accept": "application/vnd.github+json", "User-Agent": "ledgerslab-jarvis",
                       "X-GitHub-Api-Version": "2022-11-28"}
            if cached:
                headers["If-None-Match"] = cached[0]
        status, response_headers, raw = self._opener(API + path, headers)
        lower = {k.lower(): v for k, v in response_headers.items()}
        with self._lock:
            if "x-ratelimit-remaining" in lower:
                try:
                    self.remaining = int(lower["x-ratelimit-remaining"])
                    self.reset_at = float(lower.get("x-ratelimit-reset") or 0)
                except ValueError:
                    pass
            if status == 304 and cached:
                return cached[1]
            if status >= 400:
                raise LookupError(f"GitHub GET returned HTTP {status}")
            value = json.loads(raw) if raw else None
            if lower.get("etag"):
                self._cache[path] = (lower["etag"], value)
                if len(self._cache) > 500:
                    self._cache.pop(next(iter(self._cache)))
            return value


class IssueWriter:
    """The only writes Quadrahelm can make on GitHub: create a task issue, add or
    remove one of a few workflow labels, and comment. One repository only.
    Anything else is refused before a request is sent."""

    def __init__(self, token: str, repository: str, transport):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
            raise ValueError("invalid repository")
        self._token, self.repository, self.transport = token, repository, transport
        owner, name = repository.split("/", 1)
        self.base = f"/repos/{quote(owner)}/{quote(name)}"

    def __repr__(self):
        return "IssueWriter(<redacted>)"

    def _call(self, method, rel, body=None):
        allowed = (
            (method == "POST" and rel == "/issues"),
            (method == "POST" and re.fullmatch(r"/issues/\d+/(labels|comments)", rel)),
            (method == "DELETE" and re.fullmatch(r"/issues/\d+/labels/[a-z:-]+", rel)),
            (method == "GET" and re.fullmatch(r"/issues/\d+", rel)),
        )
        if not any(allowed):
            raise PermissionError(f"Quadrahelm may not {method} {rel.split('/')[1]}")
        if method in ("POST", "DELETE") and "/labels" in rel:
            names = body["labels"] if body else [rel.rsplit("/", 1)[1]]
            allowed_labels = WRITE_LABELS | (REMOVE_ONLY_LABELS if method == "DELETE" else set())
            if not set(names) <= allowed_labels:
                raise PermissionError("Quadrahelm may only change workflow labels")
        headers = {"Authorization": f"token {self._token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ledgerslab-jarvis"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        status, raw = self.transport(method, API + self.base + rel, headers, data, 30.0)
        if status >= 400 and not (method == "DELETE" and status == 404):
            raise RuntimeError(f"GitHub {method} returned HTTP {status}")
        return json.loads(raw) if raw else {}

    def issue(self, number):
        return self._call("GET", f"/issues/{int(number)}")

    def create(self, title, body, labels):
        return self._call("POST", "/issues", {"title": title, "body": body, "labels": list(labels)})

    def add_label(self, number, label):
        return self._call("POST", f"/issues/{int(number)}/labels", {"labels": [label]})

    def remove_label(self, number, label):
        return self._call("DELETE", f"/issues/{int(number)}/labels/{label}")

    def comment(self, number, body):
        return self._call("POST", f"/issues/{int(number)}/comments", {"body": body})


# --------------------------------------------------------------------------
# Journal records
# --------------------------------------------------------------------------

def decode_journal(comments, key: bytes | None = None, issue: int | None = None,
                   repo: str | None = None, bot: str | None = None):
    """Signed ``ll-pilot-v1`` records from issue comments written by a bot.
    With the hand-over key the signature is checked and failures are dropped;
    without it records are kept and marked unverified. A record must name the
    issue (and repository) it was read from, so a copy on another issue is
    ignored; ``bot`` restricts records to the runtime's own App login."""
    records = []
    for comment in comments or []:
        user = comment.get("user") or {}
        login = str(user.get("login", ""))
        if user.get("type") != "Bot" and not login.endswith("[bot]"):
            continue
        if bot and login != bot:
            continue
        match = ENVELOPE.fullmatch((comment.get("body") or "").strip())
        if not match:
            continue
        encoded, signature = match.groups()
        try:
            payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            data = json.loads(payload)
        except (binascii.Error, ValueError):
            continue
        if not isinstance(data, dict) or data.get("stage") not in FUNCTIONS:
            continue
        if issue is not None and data.get("issue") != issue:
            continue
        if repo and str(data.get("repo") or "").lower() != repo.lower():
            continue
        verified = None
        if key:
            mac = hmac.new(key, b"ledgerslab-pilot-v1\0" + payload, "sha256").hexdigest()
            if not hmac.compare_digest(mac, signature):
                continue
            verified = True
        records.append({
            "comment": comment.get("id") or "h" + hashlib.sha256(payload).hexdigest()[:16], "ts": _iso(comment.get("created_at")),
            "action": _safe(data.get("action"), 20), "stage": data["stage"],
            "function": FUNCTIONS[data["stage"]], "peer": _safe(data.get("peer"), 60),
            "vendor": _safe(data.get("vendor"), 40), "attempt": data.get("attempt"),
            "head": _safe(data.get("head"), 64) or None, "result": _safe(data.get("result"), 64) or None,
            "tests_passed": data.get("tests_passed"), "issue": data.get("issue"),
            "findings": _safe(data.get("findings"), 600) or None, "verified": verified,
            "reason": _safe(data.get("reason"), 200) or None,
            "unreadable": _codes(data.get("unreadable")), "refused": _codes(data.get("refused")),
            "free_retries": data.get("free_retries") if type(data.get("free_retries")) is int else None,
            "usd": _usd(data.get("usd")),
            # The exact response models the stage observed (signed econ), for
            # Watch Live (#208). Validated IDs only; empty when not recorded.
            "models": _models(data.get("econ")),
            "bot": _safe(user.get("login"), 60),
            # Lessons the builder was given (issue references only), signed with the record.
            "lessons": _lesson_refs(data.get("lessons")),
        })
    records.sort(key=lambda r: (r["ts"] or 0, r["comment"] or 0))
    return records


def _models(econ) -> list[str]:
    models = econ.get("models") if isinstance(econ, dict) else None
    if not isinstance(models, list):
        return []
    return [m for m in models if isinstance(m, str)
            and re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,120}", m)][:4]


def _usd(value) -> float | None:
    """A signed stage cost in dollars, kept only when it is a finite amount of at least 0."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return round(float(value), 6)


def _lesson_refs(value) -> list | None:
    """The lessons a build was given: issue references like "#55" only. None
    when the record does not say (lesson retrieval did not run)."""
    if not isinstance(value, list):
        return None
    return [x for x in value if isinstance(x, str) and re.fullmatch(r"#\d{1,7}", x)][:20]


def _codes(value) -> dict | None:
    """A signed {code: count} map, kept only when it is exactly that."""
    if not isinstance(value, dict):
        return None
    out = {_safe(k, 20): v for k, v in value.items()
           if isinstance(k, str) and re.fullmatch(r"[a-z_]{1,20}", k) and type(v) is int and v > 0}
    return out or None


def task_phase(records):
    """Where a task is in the cycle according to its journal."""
    phase = {"stage": None, "function": None, "state": "not started", "peer": None,
             "since": None, "rounds": 0, "rejections": 0}
    for r in records:
        if r["action"] == "start":
            if r["stage"] == "ready" and phase["stage"] is not None:
                phase["rounds"] += 1
            phase.update(stage=r["stage"], function=r["function"], state="working",
                         peer=r["peer"], since=r["ts"])
        elif r["action"] == "passed":
            phase.update(state="passed", since=r["ts"])
        elif r["action"] == "rejected":
            phase["rejections"] += 1
            phase.update(state="rejected", since=r["ts"])
        elif r["action"] == "released":
            phase.update(state="released", since=r["ts"])
        elif r["action"] == "failed":
            # The attempt ended without a result (its reason is signed): it is
            # not still working, and it is not a stall.
            phase.update(state="failed", since=r["ts"])
    if phase["state"] == "passed" and phase["stage"] == "review:2":
        phase["state"] = "verified"
    return phase


# --------------------------------------------------------------------------
# Durable event history
# --------------------------------------------------------------------------

class EventLog:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS jarvis_events (
      seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, ts REAL NOT NULL,
      observed REAL NOT NULL, kind TEXT NOT NULL, project TEXT, task INTEGER, agent TEXT,
      data TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS jarvis_events_ts ON jarvis_events(ts);
    CREATE TABLE IF NOT EXISTS jarvis_memory (k TEXT PRIMARY KEY, v TEXT NOT NULL);
    """

    def __init__(self, path=":memory:", clock=time.time):
        self.clock = clock
        self._lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(self.SCHEMA)
        self.changed = threading.Condition()

    def add(self, event_id, ts, kind, data, project=None, task=None, agent=None):
        with self._lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO jarvis_events(id,ts,observed,kind,project,task,agent,data)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (event_id, ts or self.clock(), self.clock(), kind, project, task, agent,
                 json.dumps(data, ensure_ascii=False)))
            added = cur.rowcount == 1
        if added:
            with self.changed:
                self.changed.notify_all()
        return added

    def after(self, seq=0, limit=500):
        with self._lock:
            rows = self.db.execute("SELECT * FROM jarvis_events WHERE seq>? ORDER BY seq LIMIT ?",
                                   (int(seq), int(limit))).fetchall()
        return [self._row(r) for r in rows]

    def window(self, since=0, until=None, limit=2000):
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM jarvis_events WHERE ts>=? AND ts<=? ORDER BY ts, seq LIMIT ?",
                (since, until if until is not None else 1e12, int(limit))).fetchall()
        return [self._row(r) for r in rows]

    def activity_counts(self, since, until, projects):
        """Count scoped events before any replay display limit is applied."""
        counts = Counter()
        with self._lock:
            for project in projects:
                rows = self.db.execute(
                    "SELECT kind, COUNT(*) FROM jarvis_events WHERE ts>=? AND ts<=? "
                    "AND project=? AND kind IN ('stage.started','stage.passed','stage.rejected',"
                    "'stage.failed','pr.merged') GROUP BY kind", (since, until, project))
                counts.update(dict(rows))
        return counts

    def last_seq(self):
        with self._lock:
            return self.db.execute("SELECT COALESCE(MAX(seq),0) FROM jarvis_events").fetchone()[0]

    def get(self, k, default=None):
        with self._lock:
            row = self.db.execute("SELECT v FROM jarvis_memory WHERE k=?", (k,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, k, v):
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO jarvis_memory(k,v) VALUES (?,?)", (k, json.dumps(v)))

    @staticmethod
    def _row(r):
        return {"seq": r["seq"], "id": r["id"], "ts": r["ts"], "observed": r["observed"],
                "kind": r["kind"], "project": r["project"], "task": r["task"], "agent": r["agent"],
                **json.loads(r["data"])}


# --------------------------------------------------------------------------
# The world model
# --------------------------------------------------------------------------

FAILURE_KINDS = {
    "protected test": ("blocked by protected test", "blocked by a protected test"),
    "tests failing": ("tests did not pass", "tests failing"),
    "empty replies": ("empty replies", "unreadable"),
    "step limit": ("step limit",),
    "funds ran out": ("budget", "funds ran out"),
    "safeguard refused": ("safeguard", "refused"),
    "gave up": ("abandon", "gave up"),
}


def failure_kinds(reason) -> list:
    """The fixed failure codes a journal reason contains, or ["other"]."""
    text = (reason or "").lower()
    found = [k for k, needles in FAILURE_KINDS.items() if any(n in text for n in needles)]
    return found or ["other"]


class Jarvis:
    def __init__(self, tower, events: EventLog, *, reader=None, writer: IssueWriter | None = None,
                 centre=None, handover_key: bytes | None = None, configured_models=(),
                 clock=time.time, poll_seconds=20, journal_limit=25, assistant=None,
                 reader_kind="unavailable", bot_login=None):
        self.tower, self.events, self.reader, self.writer = tower, events, reader, writer
        self.centre, self.key, self.clock = centre, handover_key, clock
        self.poll_seconds, self.journal_limit = poll_seconds, journal_limit
        self.assistant = assistant
        self.reader_kind = reader_kind
        self.bot = bot_login
        self.missions = None  # jarvis_missions.Missions, set by the host when available
        self.brain = None  # jarvis_brain.Brain, set by the host; a default one is used if missing
        self._pending_lock = threading.Lock()
        self.configured = {}
        for model in configured_models:
            vendor = model.split("/")[0].lower() if "/" in model else None
            if vendor:
                self.configured.setdefault({"x-ai": "xai"}.get(vendor, vendor), model)
        self._journal_cache: dict[tuple, tuple] = {}
        self._jobs: list = []
        self._state = None
        self._state_lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._last_ok = None
        self._last_error = None
        self._thread = None
        self._pending: dict[str, dict] = {}

    # -- polling -------------------------------------------------------------
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="jarvis-poll", daemon=True)
            self._thread.start()

    def _loop(self):
        while True:
            try:
                self.poll()
            except Exception as exc:  # keep polling; surface the type only
                self._last_error = type(exc).__name__
                log.warning("jarvis poll failed: %s", type(exc).__name__)
            time.sleep(self.poll_seconds)

    def _repo_get(self, project, suffix):
        reader = self.reader.get(project) if isinstance(self.reader, dict) else self.reader
        if reader is None:
            raise LookupError("no GitHub reader")
        return reader.get("/repos/" + self.tower.projects[project] + suffix)

    def continuation_blocker(self, current, project, budget_failure):
        """Replay cost evidence at proposal and again before removing the hold."""
        from types import SimpleNamespace
        from .github_app import AppAuthError
        from .handover import Journal, Handover, task_digest
        from .policy import later_reserve
        from .workforce import task_budget

        unknown = "Cannot verify the stage allowance. Check the signed task history before clearing the hold."
        agent_task = any(l.get("name") == "agent-task" for l in current["labels"])
        if not (agent_task or budget_failure):
            return None
        repo = self.tower.projects.get(project)
        if not (repo and self.key and self.bot and current.get("updated_at")):
            return unknown
        try:
            gh = SimpleNamespace(repo=repo, base="", get=lambda path: self._repo_get(project, path))
            records = Journal(gh, current["number"], task_digest(repo, current),
                              self.bot, self.key, task=current).read()
            if not records:
                return unknown
            replay = Handover(records)
            cap = task_budget(current)
            reserve = later_reserve(replay.stage, cap)
            if cap - replay.charged_usd <= reserve:
                return (f"No allowance left for {replay.stage}. Of ${cap:.2f}, "
                        f"${replay.charged_usd:.2f} is accounted for and ${reserve:.2f} "
                        "reserved for later checks. Review the budget or split the task. Hold kept.")
            if replay.stage_stalled:
                if not replay.can_reassign():
                    return "This stage already used its handoff. Inspect the failed checks before retrying. Hold kept."
                excluded = (replay.excluded(replay.stage) | replay.unresponsive()
                            | {replay.stage_failed_vendor})
                from .pilot_spend import VENDORS
                configured = {m.split("/")[0].lower() for m in self.configured.values()}
                if not (configured.intersection(VENDORS) - excluded):
                    return (f"No independent replacement for {replay.stage} is visible on this dashboard. "
                            "Check the worker and dashboard provider settings. Hold kept.")
            if replay.inconclusive:
                return "Red-team testing was inconclusive. Inspect the test evidence. Hold kept."
            if replay.rejected:
                return "The runtime stopped after rejection. Read the findings and revise the task. Hold kept."
        except (AppAuthError, LookupError, ValueError, TypeError, RuntimeError, OSError, AttributeError):
            return unknown

    def _journals(self, project, tasks):
        """Journal records for tasks the runtime has touched, re-read only
        when the issue changed (its updated_at moved)."""
        out = {}
        candidates = [t for t in tasks if "agent-task" in t["labels"] or
                      any(p["branch"].startswith("agent/issue-") for p in t["prs"])]
        candidates.sort(key=lambda t: t.get("updated_at") or "", reverse=True)
        candidates.sort(key=lambda t: "needs-human" not in t["labels"])
        for task in candidates[: self.journal_limit]:
            key = (project, task["number"])
            cached = self._journal_cache.get(key)
            if cached and cached[0] == task.get("updated_at"):
                out[task["number"]] = cached[1]
                continue
            try:
                comments = []
                for page in range(1, 11):
                    batch = self._repo_get(project, f"/issues/{task['number']}/comments?per_page=100&page={page}")
                    comments += batch or []
                    if len(batch or []) < 100:
                        break
                records = decode_journal(comments, self.key, task["number"],
                                         self.tower.projects.get(project), self.bot)
                self._journal_cache[key] = (task.get("updated_at"), records)
                out[task["number"]] = records
            except Exception:
                if cached:
                    out[task["number"]] = cached[1]
        for task in candidates[self.journal_limit:]:
            # Beyond the read limit nothing is fetched, but history already read
            # for this exact version of the issue is still true: keep it, so a
            # task never loses its records because newer tasks arrived.
            cached = self._journal_cache.get((project, task["number"]))
            if cached and cached[0] == task.get("updated_at"):
                out[task["number"]] = cached[1]
        return out

    def _actions(self, project):
        """In-progress and recent workflow jobs that run the agents."""
        try:
            runs = self._repo_get(project, "/actions/runs?per_page=20").get("workflow_runs", [])
        except Exception:
            return None
        jobs = []
        for run in runs:
            if run.get("name") not in ("ledgerslab", "caliber-agent", "project-dispatch"):
                continue
            recent = (self.clock() - (_iso(run.get("updated_at")) or 0)) < 3 * 3600
            if run.get("status") != "completed" or recent:
                try:
                    batch = self._repo_get(project, f"/actions/runs/{run['id']}/jobs?per_page=50")
                except Exception:
                    continue
                for job in batch.get("jobs", []):
                    match = JOB_ISSUE.search(job.get("name") or "")
                    jobs.append({
                        "id": job.get("id"), "run": run.get("id"), "workflow": _safe(run.get("name"), 60),
                        "name": _safe(job.get("name"), 120), "status": job.get("status"),
                        "conclusion": job.get("conclusion"), "started": _iso(job.get("started_at")),
                        "completed": _iso(job.get("completed_at")),
                        "issue": int(match[1]) if match else None,
                        "url": _safe(job.get("html_url"), 300), "event": _safe(run.get("event"), 40),
                    })
        return jobs

    def poll(self):
        with self._poll_lock:
            now = self.clock()
            snapshot = self.tower.snapshot()
            journals, jobs = {}, {}
            for view in snapshot["projects"]:
                if not view.get("repository") or view.get("status") == "unavailable":
                    continue
                journals[view["name"]] = self._journals(view["name"], view["tasks"])
                jobs[view["name"]] = self._actions(view["name"])
            state = self._build(snapshot, journals, jobs, now)
            self._record_events(state, snapshot, journals, jobs)
            with self._state_lock:
                self._state = state
            if any(p["status"] in ("connected",) for p in state["projects"]):
                self._last_ok = now
            return state

    def state(self):
        with self._state_lock:
            state = self._state
        if state is None:
            state = self.poll()
        now = self.clock()
        state = dict(state)
        state["now"] = now
        state["age_seconds"] = round(now - state["observed_at"], 1)
        state["stale"] = self._last_ok is None or now - self._last_ok > STALE_AFTER
        state["last_seq"] = self.events.last_seq()
        state["poll_error"] = self._last_error
        dismissed = set(self.events.get(DISMISSED_KEY, []) or [])
        state["proposals"] = [p for p in state.get("proposals") or [] if p["key"] not in dismissed]
        return state

    # -- model ----------------------------------------------------------------
    def _build(self, snapshot, journals, jobs, now):
        projects, tasks, agents, edges, prs = [], [], {}, [], {}
        for view in snapshot["projects"]:
            name = view["name"]
            project_jobs = jobs.get(name)
            running_jobs = {j["issue"]: j for j in (project_jobs or []) if j["status"] in
                            ("in_progress", "queued") and j["issue"]}
            finished_jobs = defaultdict(list)
            for j in project_jobs or []:
                if j["issue"] and j["completed"]:
                    finished_jobs[j["issue"]].append(j["completed"])
            projects.append({
                "id": f"project:{name}", "name": name, "repository": view.get("repository"),
                "status": view.get("status"), "fetched_at": view.get("fetched_at"),
                "actions": "connected" if project_jobs is not None else "unavailable",
                "counts": dict(Counter(t["status"] for t in view.get("tasks", []))),
            })
            for t in view.get("tasks", []):
                records = journals.get(name, {}).get(t["number"], [])
                for r in records:
                    if not r.get("peer"):
                        # A record that names no peer is still evidence, but it must not
                        # pose as a known agent: it gets its own, plainly named identity.
                        r["peer"] = f"unidentified-{r.get('vendor') or 'agent'}"
                phase = task_phase(records)
                job = running_jobs.get(t["number"])
                working = phase["state"] == "working" and phase["since"] and now - phase["since"] < ACTIVE_WINDOW
                if phase["state"] == "working" and "needs-human" in t["labels"] and not job:
                    phase["state"], working = "halted", False
                if (working and project_jobs is not None and not job and
                        any(c >= (phase["since"] or 0) for c in finished_jobs.get(t["number"], []))):
                    # The run that owned this stage has ended without an outcome record.
                    phase["state"], working = "stalled", False
                if phase["state"] == "working" and not working:
                    phase["state"] = "stalled"
                node = {
                    "id": f"task:{name}#{t['number']}", "project": name, "number": t["number"],
                    "title": t["title"], "url": t["url"], "status": t["status"], "labels": t["labels"],
                    "blockers": t["blockers"], "dependencies": t["dependencies"],
                    "updated_at": t.get("updated_at"), "created_at": t.get("created_at"),
                    "phase": phase, "job": job, "journal": records[-30:],
                    # Current only when this poll carried the journal for this
                    # version of the issue; a cache entry alone is not enough.
                    "journal_current": bool(t.get("updated_at") and
                                            t["number"] in journals.get(name, {}) and
                                            self._journal_cache.get((name, t["number"]), (None,))[0]
                                            == t["updated_at"]),
                    "prs": [{k: p.get(k) for k in ("number", "title", "url", "state", "draft", "branch", "merged", "head")}
                            for p in t["prs"]],
                    "agent_task": "agent-task" in t["labels"],
                    # The local ledger's own evidence of work on this task.
                    "local_work": bool(t.get("attempts") or t.get("worker")),
                }
                node["attention"] = self._attention(node)
                # On the whole journal: the node keeps only the newest 30 records,
                # and an earlier build decides whether the verifier was independent.
                node["evidence"] = evidence.classify({**node, "journal": records})
                tasks.append(node)
                for dep in t["dependencies"]:
                    edges.append({"source": f"task:{name}#{dep}", "target": node["id"], "kind": "depends"})
                edges.append({"source": f"project:{name}", "target": node["id"], "kind": "contains"})
                for pr in node["prs"][:2]:
                    pid = f"pr:{name}#{pr['number']}"
                    prs[pid] = {**pr, "id": pid, "project": name}
                    edges.append({"source": node["id"], "target": pid, "kind": "delivers"})
                touched = []
                for r in records:
                    agent = agents.setdefault(r["peer"], self._agent_stub(r))
                    agent["projects"].add(name)
                    agent["history"].append({**r, "project": name, "task": t["number"],
                                             "title": t["title"]})
                    if r["peer"] not in touched:
                        touched.append(r["peer"])
                for i, peer in enumerate(touched):
                    fn = next((r["function"] for r in records if r["peer"] == peer), None)
                    edges.append({"source": f"agent:{peer}", "target": node["id"], "kind": "works",
                                  "function": fn,
                                  "active": bool(working and phase["peer"] == peer)})
                    if i:
                        edges.append({"source": f"agent:{touched[i - 1]}", "target": f"agent:{peer}",
                                      "kind": "handoff", "task": node["id"]})
                if working:
                    a = agents[phase["peer"]]
                    a["current"] = {"task": node["id"], "number": t["number"], "project": name,
                                    "title": t["title"], "function": phase["function"],
                                    "since": phase["since"], "job": job}
            for w in view.get("workers", []):
                aid = w.get("agent_id") or "unknown"
                peer = agents.setdefault(aid, {
                    "id": f"agent:{aid}", "peer": aid, "vendor": w.get("vendor"), "projects": set(),
                    "history": [], "current": None, "models": set(), "ledger_runs": []})
                peer["projects"].add(name)
                peer.setdefault("models", set()).update(
                    m for m in [w.get("model")] + list(w.get("response_models") or []) if m)
                peer.setdefault("ledger_runs", []).append({k: w.get(k) for k in (
                    "task", "function", "provider", "model", "started_at", "finished_at",
                    "availability", "outcome", "tests_passed", "usage")})
        agent_list = [self._agent_view(a, now) for a in agents.values()]
        attention = [t for t in tasks if t["attention"]]
        attention.sort(key=lambda t: {"critical": 0, "warning": 1, "info": 2}[t["attention"]["level"]])
        return {
            "observed_at": now, "projects": projects, "tasks": tasks, "agents": agent_list,
            "prs": list(prs.values()), "edges": edges, "attention": attention[:20],
            "signals": self._signals(tasks, agent_list, jobs, now),
            "summary": self._summary(tasks, agent_list, now),
            "performance": self._performance(agent_list),
            "learning": self._learning(tasks, now),
            "sources": self._sources(snapshot, journals, jobs),
            "capabilities": self.capabilities(),
            "ledger": snapshot.get("ledger"),
            "runs": self._runs(jobs),
            "proposals": self._proposals(snapshot),
        }

    @staticmethod
    def _proposals(snapshot, limit=50):
        """Follow-up tasks the Control Tower suggests (``proposals`` in the
        overview, when that build has them). Suggestions only: nothing is
        created until the administrator approves one and confirms."""
        try:
            from .overview import build_overview
            found = build_overview(snapshot).get("proposals") or []
        except Exception:
            return []
        out, seen = [], set()
        for item in found if isinstance(found, list) else []:
            if not isinstance(item, dict):
                continue
            kind, issue = str(item.get("kind") or ""), str(item.get("issue") or "")
            if not PROPOSAL_KIND.fullmatch(kind) or not PROPOSAL_ISSUE.fullmatch(issue):
                continue
            key = f"{kind}:{issue}"
            if key in seen:
                continue
            seen.add(key)
            out.append({"key": key, "kind": kind, "issue": issue,
                        "title": str(item.get("title") or "")[:110],
                        "reason": str(item.get("reason") or "")[:300]})
        return out[:limit]

    @staticmethod
    def _runs(jobs, limit=80):
        """Recent GitHub Actions jobs, newest first. None per project means
        the runs could not be read, which the page shows as unavailable."""
        runs = []
        for project, project_jobs in jobs.items():
            for j in project_jobs or []:
                runs.append({**{k: j.get(k) for k in ("id", "run", "workflow", "name", "status", "conclusion",
                                                      "started", "completed", "issue", "url", "event")},
                             "project": project})
        runs.sort(key=lambda j: j["started"] or j["completed"] or 0, reverse=True)
        return runs[:limit]

    def _agent_stub(self, record):
        return {"id": f"agent:{record['peer']}", "peer": record["peer"], "vendor": record["vendor"],
                "projects": set(), "history": [], "current": None, "models": set(), "ledger_runs": []}

    def _agent_view(self, a, now):
        history = sorted(a["history"], key=lambda r: r["ts"] or 0)
        outcomes = [r for r in history if r["action"] in ("passed", "rejected")]
        by_fn = defaultdict(Counter)
        for r in outcomes:
            by_fn[r["function"]][r["action"]] += 1
        for r in history:  # attempts that ended without a verdict count against a rate too
            if r["action"] == "failed" and r.get("function"):
                by_fn[r["function"]]["failed"] += 1
        last = history[-1]["ts"] if history else max(
            [r.get("started_at") or 0 for r in a.get("ledger_runs", [])] or [0]) or None
        busy_ledger = any(r.get("availability") == "busy" for r in a.get("ledger_runs", []))
        availability = ("working" if a["current"] or busy_ledger else
                        "idle" if last and now - last < 7 * 86400 else "dormant" if last else "unknown")
        models = sorted(a.get("models") or [])
        configured = self.configured.get((a.get("vendor") or "").lower())
        return {
            "id": a["id"], "peer": a["peer"], "vendor": a.get("vendor"),
            "name": self._agent_name(a["peer"], a.get("vendor")),
            "models": models, "configured_model": configured,
            "model_source": "observed" if models else ("configured" if configured else "unknown"),
            "projects": sorted(a["projects"]), "availability": availability,
            "current": a["current"], "last_active": last,
            "function": a["current"]["function"] if a["current"] else None,
            "stats": {fn: dict(c) for fn, c in by_fn.items()},
            "completed": sum(1 for r in outcomes if r["action"] == "passed"),
            "rejected": sum(1 for r in outcomes if r["action"] == "rejected"),
            "history": history[-40:], "ledger_runs": a.get("ledger_runs", [])[:20],
        }

    @staticmethod
    def _agent_name(peer, vendor):
        base = (vendor or peer or "agent").replace("peer-", "")
        if (peer or "").startswith("unidentified-"):
            return "Unidentified " + (vendor or "agent")
        return {"anthropic": "Anthropic peer", "openai": "OpenAI peer", "google": "Google peer",
                "xai": "xAI peer", "x-ai": "xAI peer", "moonshotai": "Moonshot AI peer",
                "deepseek": "DeepSeek peer", "qwen": "Qwen peer", "mistralai": "Mistral AI peer"}.get(base.lower(), _safe(peer, 60))

    @staticmethod
    def _parked(task):
        """An agent task that was put on hold before any agent touched it and
        is held by that label alone. Anything the runtime stopped, anything
        with a record, a pull request or an unmet dependency, is not parked."""
        held = set(task["labels"]) & set(HOLD_LABELS)
        # "No work" has to be known, not assumed: an empty journal also means
        # the read failed or the task fell outside the journal limit. A job
        # running for it, or an attempt or owner in the local ledger, is work.
        untouched = (task.get("journal_current") is True and not task["journal"]
                     and not task.get("prs") and not task.get("job")
                     and not task.get("local_work"))
        return (held == {"hold"} and task["phase"]["state"] == "not started" and untouched
                and set(task["blockers"]) <= {"Label: hold", "Ready label missing"})

    @staticmethod
    def _attention(task):
        phase = task["phase"]
        if task["status"] in ("merged", "closed"):
            return None
        if phase["state"] in ("rejected", "halted") or "needs-human" in task["labels"]:
            last = next((r for r in reversed(task["journal"]) if r["action"] == "rejected"), None)
            why = ("Rejected by an independent verifier" if phase["state"] == "rejected" else
                   f"Runtime stopped after {phase['rejections']} rejection(s) and asked for a human"
                   if phase["rejections"] else "Runtime asked for a human")
            if "needs-human" in task["labels"] and phase["state"] == "failed":
                failed = next((r for r in reversed(task["journal"]) if r["action"] == "failed"), None)
                if failed:
                    why = f"{failed['function']} failed on {failed['vendor']}. Check the task journal before retrying."
                if failed and "budget" in (failed.get("reason") or "").lower():
                    why = "The last attempt exhausted its stage budget. Clearing the hold adds no funds."
            return {"level": "critical", "reason": why, "findings": last.get("findings") if last else None}
        if phase["state"] == "stalled":
            return {"level": "critical", "reason": "Stage has no outcome and its run is no longer active"}
        if phase["state"] == "failed":
            last = next((r for r in reversed(task["journal"]) if r["action"] == "failed"), None)
            return {"level": "warning", "reason": "The last attempt failed"
                    + (f": {last['reason']}" if last and last.get("reason") else "")
                    + ". The runtime retries or hands it to another vendor while budget allows."}
        if task["status"] == "failed":
            return {"level": "critical", "reason": "Retry limit reached"}
        if task["status"] == "awaiting approval":
            return {"level": "warning", "reason": "Verified work awaiting your approval"}
        if task["status"] == "blocked" and task["agent_task"]:
            if Jarvis._parked(task):
                # AJ's own backlog, not an alert: he parked it and nothing has
                # happened to it since. It stays listed, outside Needs you.
                return {"level": "info", "reason": "On hold: parked until you release it"}
            return {"level": "warning", "reason": "; ".join(task["blockers"][:2]) or "Blocked"}
        if task["agent_task"] and "ready" not in task["labels"]:
            return {"level": "info", "reason": "Labelled agent-task but not ready"}
        return None

    def _signals(self, tasks, agents, jobs, now):
        """Proactive observations, each backed by the records it cites.
        Nothing here is predicted; every signal names its evidence."""
        out = []

        def add(kind, level, text, task=None, evidence=None):
            out.append({"id": f"{kind}:{task['id'] if task else '-'}", "kind": kind, "level": level,
                        "text": text, "task": task["id"] if task else None,
                        "number": task["number"] if task else None,
                        "project": task["project"] if task else None, "evidence": evidence or []})

        live = [t for t in tasks if t["status"] not in ("merged", "closed")]
        for t in live:
            ph = t["phase"]
            if ph["state"] == "stalled":
                add("stalled", "critical", f"#{t['number']} has a {ph['function']} stage with no outcome and "
                    "no active run.", t, [f"stage started {int((now - (ph['since'] or now)) // 60)} min ago"])
            if ph["state"] == "verified" and t["status"] not in ("merged",):
                hours = (now - (ph["since"] or now)) / 3600
                if hours >= 1:
                    add("review_bottleneck", "warning", f"#{t['number']} passed independent verification "
                        f"{hours:.0f} h ago and is still not merged.", t, [f"verified at {ph['since']}"])
        for project, project_jobs in jobs.items():
            failed = [j for j in project_jobs or [] if j["issue"] and j["conclusion"] == "failure"
                      and (j["completed"] or 0) >= now - 86400]
            for j in failed:
                t = next((x for x in live if x["project"] == project and x["number"] == j["issue"]), None)
                if t and not any(r["ts"] and r["ts"] > j["completed"] for r in t["journal"]):
                    add("run_failed", "warning", f"The run for #{j['issue']} failed and nothing has run since.",
                        t, [j["url"]])
        # Repeated mistakes: the same rejection reason more than once.
        reasons = defaultdict(list)
        for t in tasks:
            for r in t["journal"]:
                if r["action"] == "rejected" and r.get("findings"):
                    words = frozenset(w for w in re.findall(r"[a-z]{4,}", r["findings"].lower())[:40])
                    reasons[words].append((t, r))
        groups = []
        for words, hits in reasons.items():
            merged = next((g for g in groups if len(g[0] & words) >= 0.5 * max(1, min(len(g[0]), len(words)))), None)
            if merged:
                merged[1].extend(hits)
            else:
                groups.append([words, list(hits)])
        for _, hits in groups:
            if len(hits) >= 2:
                t, r = hits[-1]
                numbers = sorted({f"#{x['number']}" for x, _ in hits})
                add("repeated_rejection", "warning", f"The same rejection reason has come up {len(hits)} times "
                    f"({', '.join(numbers)}): “{r['findings'][:140]}”", t,
                    [f"{x['peer']} at {x['ts']}" for _, x in hits])
        self._same_failure(add, out, live, now)
        working = sum(a["availability"] == "working" for a in agents)
        queued = [t for t in live if t["agent_task"] and "ready" in t["labels"] and t["phase"]["state"]
                  in ("not started",) and not set(t["labels"]) & set(HOLD_LABELS) and t["status"] != "blocked"]
        held = [t for t in live if t["agent_task"] and set(t["labels"]) & set(HOLD_LABELS)]
        if agents and not working:
            if queued:
                add("idle_with_queue", "warning", f"No agent is working, yet {len(queued)} ready task(s) are "
                    "queued. The autonomous queue may be switched off or waiting for its hourly wake.",
                    queued[0], [f"#{t['number']}" for t in queued])
            elif held:
                add("idle_held", "info", f"The workforce is idle; {len(held)} task(s) are held for a human.",
                    held[0], [f"#{t['number']}" for t in held])
            else:
                add("idle_empty", "info", "The workforce is idle and the queue is empty: give it a task.")
        if len(queued) >= 2 and working <= 1:
            numbers = {t["number"] for t in queued}
            independent = [t for t in queued if not set(t["dependencies"]) & numbers]
            if len(independent) >= 2:
                add("parallel", "info", f"{len(independent)} independent ready tasks could run in parallel; "
                    "raise `parallel` in the LEDGERSLAB variable if capacity allows.", independent[0],
                    [f"#{t['number']}" for t in independent])
        by_number = {(t["project"], t["number"]): t for t in tasks}
        for t in live:
            for dep in t["dependencies"]:
                d = by_number.get((t["project"], dep))
                if d and d["status"] not in ("merged", "closed") and (
                        set(d["labels"]) & set(HOLD_LABELS) or d["phase"]["state"] in ("halted", "rejected")):
                    add("blocked_chain", "warning", f"#{t['number']} waits on #{dep}, which is itself waiting "
                        "for a human.", t, [f"#{dep}: {', '.join(sorted(set(d['labels']) & set(HOLD_LABELS))) or d['phase']['state']}"])
        rank = {"critical": 0, "warning": 1, "info": 2}
        out.sort(key=lambda x: rank[x["level"]])
        return out

    # Failures that say more about the task or the test environment than about
    # a model: these kinds repeat whoever builds. (Running out of budget or
    # giving up are consequences, not causes, so they are not grouped on.)
    ENVIRONMENT_KINDS = ("tests failing", "protected test", "step limit", "safeguard refused")

    def _same_failure(self, add, out, live, now, window=72 * 3600):
        """Builders from two or more vendors failing the same way, on one task
        or across tasks, within three days. Retrying with another model or a
        bigger budget will not help; the task or its environment needs a look
        first. Spend is the signed total, with unsigned attempts noted."""
        def failures(t):
            return [r for r in t["journal"] if r["action"] == "failed" and (r["ts"] or 0) >= now - window]

        def spend(records):
            known = [r["usd"] for r in records if r.get("usd") is not None]
            text = f"${sum(known):.2f} signed"
            missing = len(records) - len(known)
            return text + (f", {missing} attempt(s) with no signed cost" if missing else "")

        def still_failing(t):
            outcome = next((r for r in reversed(t["journal"]) if r["action"] != "start"), None)
            return bool(outcome) and outcome["action"] == "failed"

        across = defaultdict(list)
        for t in live:
            if not still_failing(t):
                continue          # it has recovered since: nothing to look at
            by_kind = defaultdict(list)
            for r in failures(t):
                for kind in failure_kinds(r.get("reason")):
                    if kind in self.ENVIRONMENT_KINDS:
                        by_kind[kind].append(r)
                        across[kind].append((t, r))
            shared = [(kind, rs) for kind, rs in by_kind.items()
                      if len(rs) >= 3 and len({r["vendor"] for r in rs if r.get("vendor")}) >= 2]
            if shared:     # one signal per task: the kind seen most often
                kind, records = max(shared, key=lambda item: len(item[1]))
                vendors = sorted({r["vendor"] for r in records if r.get("vendor")})
                add("same_failure", "critical",
                    f"#{t['number']}: builders from {len(vendors)} vendors failed the same way "
                    f"{len(records)} times ({kind}). That usually points at the task or the test "
                    "environment rather than the model: look before retrying or raising its budget.", t,
                    [", ".join(vendors), spend(records), f"last: {records[-1].get('reason') or kind}"])
        for kind, hits in sorted(across.items()):
            numbers = sorted({t["number"] for t, _ in hits})
            vendors = sorted({r["vendor"] for _, r in hits if r.get("vendor")})
            if len(numbers) >= 2 and len(vendors) >= 2 and len(hits) >= 4:
                first = min((t for t, _ in hits), key=lambda t: (t["project"], t["number"]))
                out.append({"id": f"same_failure_across_tasks:{kind}", "kind": "same_failure_across_tasks",
                            "level": "critical",
                            "text": f"{len(numbers)} tasks ({', '.join(f'#{n}' for n in numbers)}) failed the "
                                    f"same way {len(hits)} times ({kind}) with builders from {len(vendors)} "
                                    "vendors. Check the test environment before anything else runs.",
                            "task": first["id"], "number": first["number"], "project": first["project"],
                            "evidence": [", ".join(vendors), spend([r for _, r in hits])]})

    def _summary(self, tasks, agents, now):
        day = now - 86400
        recent = [r for t in tasks for r in t["journal"] if (r["ts"] or 0) >= day]
        merged = [t for t in tasks if any(p["state"] == "merged" and (_iso(p.get("merged")) or 0) >= day
                                          for p in t["prs"])]
        return {
            "agents_working": sum(a["availability"] == "working" for a in agents),
            "agents_known": len(agents),
            "tasks_in_flight": sum(t["phase"]["state"] == "working" for t in tasks),
            "tasks_open": sum(t["status"] not in ("merged", "closed") for t in tasks),
            "blocked": sum(t["status"] == "blocked" or t["phase"]["state"] in ("rejected", "stalled", "failed")
                           for t in tasks if t["status"] not in ("merged", "closed")),
            "needs_you": sum(1 for t in tasks if t["attention"] and t["attention"]["level"] != "info"),
            "stages_passed_24h": sum(r["action"] == "passed" for r in recent),
            "rejections_24h": sum(r["action"] == "rejected" for r in recent),
            "verified_24h": sum(r["action"] == "passed" and r["stage"] == "review:2" for r in recent),
            "merged_24h": len(merged),
            "evidence": evidence.counts(tasks),
        }

    @staticmethod
    def _learning(tasks, now, weeks=8):
        """Is the workforce getting better? Week by week, from the signed
        journals: each vendor's build outcomes and first-time pass rate, and
        why builds failed. Unknown stays null; a rate needs MIN_RATE_SAMPLES."""
        start = now - weeks * 7 * 86400
        week_of = lambda ts: time.strftime("%Y-%m-%d", time.gmtime(ts - (ts % 86400)
                                            - time.gmtime(ts).tm_wday * 86400))
        labels = [week_of(now - (weeks - 1 - i) * 7 * 86400) for i in range(weeks)]
        builds = defaultdict(lambda: defaultdict(Counter))   # vendor -> week -> outcome
        reasons = defaultdict(Counter)                        # week -> failure kind
        first = defaultdict(lambda: defaultdict(Counter))     # vendor -> week -> first-try outcome
        told = {True: Counter(), False: Counter()}            # builder given lessons? -> outcome
        for task in tasks:
            seen_build = counted = False
            for r in sorted(task.get("journal") or [], key=lambda r: r.get("ts") or 0):
                if r.get("function") != "build" or r.get("action") not in ("passed", "rejected", "failed"):
                    continue
                ts, vendor = r.get("ts"), (r.get("vendor") or "unknown")
                if not ts or ts < start:
                    continue
                week = week_of(ts)
                builds[vendor][week][r["action"]] += 1
                if r.get("lessons") is not None and not counted:
                    # Per task, its first build that says which lessons it got
                    # (older records do not say and are left out, not guessed).
                    told[bool(r["lessons"])][r["action"]] += 1
                    counted = True
                if not seen_build:
                    first[vendor][week]["passed" if r["action"] == "passed" else "not"] += 1
                    seen_build = True
                if r["action"] == "failed":
                    for kind in failure_kinds(r.get("reason")):
                        reasons[week][kind] += 1
        vendors = []
        for vendor in sorted(builds):
            series = []
            for week in labels:
                c, f = builds[vendor][week], first[vendor][week]
                ended = c["passed"] + c["rejected"] + c["failed"]
                tried = f["passed"] + f["not"]
                series.append({"week": week, "passed": c["passed"], "rejected": c["rejected"],
                               "failed": c["failed"], "ended": ended,
                               "pass_rate": round(c["passed"] / ended, 3) if ended >= MIN_RATE_SAMPLES else None,
                               "first_try": f["passed"], "first_tries": tried})
            vendors.append({"vendor": vendor, "weeks": series})
        def effect(c):
            ended = c["passed"] + c["rejected"] + c["failed"]
            return {"passed": c["passed"], "ended": ended,
                    "pass_rate": round(c["passed"] / ended, 3) if ended >= MIN_RATE_SAMPLES else None}
        return {"weeks": labels, "vendors": vendors,
                # Do lessons help? Builds whose builder was given confirmed lessons
                # against builds without, over the same weeks. Only builds whose record says
                # which lessons it was given (an empty list counts as none).
                "lessons_effect": {"with": effect(told[True]), "without": effect(told[False])},
                "failures": [{"week": w, **dict(reasons[w])} for w in labels],
                "failure_kinds": list(FAILURE_KINDS),
                "note": f"From the signed journals of the {len(tasks)} most recently active tasks this "
                        f"dashboard reads; a weekly rate is shown only from {MIN_RATE_SAMPLES} ended builds."}

    @staticmethod
    def _performance(agents):
        vendors = []
        for a in agents:
            stats = a["stats"]
            starts = sum(1 for r in a["history"] if r["action"] == "start")
            built = stats.get("build", {})
            # Every build attempt that ended counts: passed, rejected, or failed
            # (gave up, step limit, empty replies, refused budget).
            done = built.get("passed", 0) + built.get("rejected", 0) + built.get("failed", 0)
            vendors.append({
                "agent": a["id"], "name": a["name"], "vendor": a["vendor"], "starts": starts,
                "passed": a["completed"], "rejected": a["rejected"],
                "by_function": stats,
                "build_pass_rate": (round(built.get("passed", 0) / done, 3)
                                    if done >= MIN_RATE_SAMPLES else None),
                "build_failed": built.get("failed", 0),
                "samples": done,
            })
        return {"agents": vendors, "note": "Counts are journal records observed by this dashboard;"
                f" a build rate counts failed and abandoned attempts and is shown only from"
                f" {MIN_RATE_SAMPLES} ended builds."}

    def _sources(self, snapshot, journals, jobs):
        return {
            "github": [{"project": p["name"], "status": p.get("status"), "fetched_at": p.get("fetched_at")}
                       for p in snapshot["projects"]],
            "github_access": self.reader_kind,
            "journal": "signature verified" if self.key else "read (signatures not verified on this host)",
            "actions": {k: ("connected" if v is not None else "unavailable") for k, v in jobs.items()},
            "ledger": snapshot.get("ledger", {}).get("status"),
            "writes": "enabled" if self.writer else "not configured",
            "controls": (self.centre.publication.get("status") if self.centre else "not configured"),
            "assistant": "language model" if self.assistant else "built-in commands only",
            "why": self._source_reasons(snapshot),
        }

    def _source_reasons(self, snapshot):
        """What each degraded source is missing on this host, by setting name
        only (never a value), so Settings says what to fix instead of a bare
        status. Unknown stays unknown: nothing here invents a figure."""
        why = {}
        if snapshot.get("ledger", {}).get("status") != "connected":
            why["ledger"] = ("This host has no readable run ledger, so spending is unknown (not zero). "
                             "Usually no run has sent its records here: runs send them only to the address in "
                             "LEDGERSLAB_TOWER_INGEST_URL, signed with LEDGERSLAB_TOWER_INGEST_SECRET "
                             "(32+ characters), which this host must also hold. Otherwise the ledger file "
                             "could not be read.")
        if not self.key:
            why["journal"] = ("Journal entries are shown but their signatures are not checked: this host "
                              "has no journal key (LEDGERSLAB_PILOT_HANDOVER_KEY, 32+ characters).")
        if not self.centre:
            why["controls"] = "No Control Centre on this host (LEDGERSLAB_CONTROL_DB)."
        else:
            status = self.centre.publication.get("status")
            if status == "not configured":
                why["controls"] = ("Controls apply on this host only and are not published to the hosted runners "
                                   "(needs LEDGERSLAB_CONTROL_ISSUE, LEDGERSLAB_CONTROL_KEY and "
                                   "LEDGERSLAB_CONTROL_PUBLISH_TOKEN).")
            elif status == "failed":
                why["controls"] = ("The last control change could not be published to the control issue; "
                                   "check LEDGERSLAB_CONTROL_PUBLISH_TOKEN can write to it, then save the change again.")
            elif status != "confirmed":
                why["controls"] = ("Not yet confirmed that the hosted runners have the current controls: "
                                   "nothing has been published since this host started.")
        if not self.writer:
            why["writes"] = ("No GitHub writes on this host: needs LEDGERSLAB_JARVIS_TOKEN (or "
                             "LEDGERSLAB_CONTROL_PUBLISH_TOKEN) and the Ledger's Lab repository configured.")
        if not self.assistant:
            why["assistant"] = ("Only built-in commands: no language model is set up on this host "
                                "(JARVIS_OPENROUTER_KEY and JARVIS_MODEL, with spend controls).")
        return why

    def capabilities(self):
        return {
            "write_repository": self.writer.repository if self.writer else None,
            "kill_switch": self.centre is not None,
            "assistant": self.assistant is not None,
        }

    # -- events ----------------------------------------------------------------
    def _record_events(self, state, snapshot, journals, jobs):
        add = self.events.add
        for project, by_task in journals.items():
            for number, records in by_task.items():
                for r in records:
                    kind = {"start": "stage.started", "passed": "stage.passed",
                            "rejected": "stage.rejected", "released": "stage.released",
                            "failed": "stage.failed"}.get(r["action"])
                    if not kind:
                        continue
                    add(f"journal:{project}#{number}:{r['comment']}", r["ts"], kind, {
                        "function": r["function"], "stage": r["stage"], "vendor": r["vendor"],
                        "attempt": r["attempt"], "tests_passed": r["tests_passed"],
                        "head": r["result"] or r["head"], "findings": r["findings"],
                        "verified": r["verified"], "reason": r["reason"],
                        "unreadable": r["unreadable"], "refused": r["refused"],
                        "free_retries": r["free_retries"]},
                        project, number, f"agent:{r['peer']}")
        for project, project_jobs in jobs.items():
            for job in project_jobs or []:
                if not job["issue"]:
                    continue  # queue discovery jobs are housekeeping, not agent work
                if job["started"]:
                    add(f"job:{job['id']}:start", job["started"], "job.started",
                        {"name": job["name"], "workflow": job["workflow"], "url": job["url"]},
                        project, job["issue"])
                if job["completed"]:
                    add(f"job:{job['id']}:done", job["completed"], "job.completed",
                        {"name": job["name"], "conclusion": job["conclusion"], "url": job["url"]},
                        project, job["issue"])
        for sig in state.get("signals", []):
            if sig["level"] != "info":
                add(f"signal:{sig['id']}:{int(state['observed_at'] // 86400)}", state["observed_at"],
                    "signal.raised", {"text": sig["text"], "level": sig["level"], "signal": sig["kind"]},
                    sig["project"], sig["number"])
        previous = self.events.get("task_status", {})
        current = {}
        for t in state["tasks"]:
            current[t["id"]] = t["status"]
            old = previous.get(t["id"])
            if old is not None and old != t["status"]:
                add(f"status:{t['id']}:{old}>{t['status']}:{int(state['observed_at'])}",
                    state["observed_at"], "task.status", {"from": old, "to": t["status"],
                                                           "title": t["title"]}, t["project"], t["number"])
            for pr in t["prs"]:
                if pr["state"] == "merged":
                    add(f"merged:{t['project']}#{pr['number']}", _iso(pr.get("merged")) or state["observed_at"],
                        "pr.merged", {"pr": pr["number"], "title": pr["title"], "url": pr["url"]},
                        t["project"], t["number"])
        self.events.put("task_status", current)
        for e in snapshot.get("events", [])[:200]:
            m = re.fullmatch(r"(.+)#(\d+)", e.get("key") or "")
            add("audit:" + hashlib.sha256(json.dumps([e.get("ts"), e.get("key"), e.get("action"),
                                                      e.get("actor")]).encode()).hexdigest()[:24],
                e.get("ts"), "runtime.audit", {"action": e.get("action"), "actor": e.get("actor")},
                None, int(m[2]) if m else None)

    # -- lookups ----------------------------------------------------------------
    def find_task(self, state, project=None, number=None, node_id=None):
        for t in state["tasks"]:
            if node_id and t["id"] == node_id:
                return t
            if number is not None and t["number"] == number and (project is None or t["project"] == project):
                return t
        return None

    def find_agent(self, state, ref):
        ref = (ref or "").lower().replace("agent:", "")
        for a in state["agents"]:
            if ref and (ref == a["peer"].lower() or ref == (a["vendor"] or "").lower()
                        or ref in a["name"].lower()):
                return a
        return None

    # -- collective memory -------------------------------------------------------
    def memory(self, trusted_ids=()):
        """Lessons from the runtime's signed memory on Ledger's Lab, cached for
        ten minutes. Without the hand-over key and the runtime's bot login the
        lessons cannot be verified, so none are shown."""
        cached = getattr(self, "_memory_cache", None)
        if cached and self.clock() - cached[0] < 600:
            return cached[1]
        repo = self.tower.projects.get("Ledger’s Lab")
        if not (self.key and self.bot and repo):
            missing = [n for n, ok in (("LEDGERSLAB_PILOT_HANDOVER_KEY", self.key),
                                       ("LEDGERSLAB_PILOT_BOT_LOGIN", self.bot)) if not ok]
            return {"status": "unavailable", "lessons": [], "volumes": [], "repository": repo,
                    "reason": "Lessons are signed by the runtime. This host cannot verify them without "
                              + " and ".join(missing) + ", so none are shown."}
        from .memory import Memory
        reader = self.reader.get("Ledger’s Lab") if isinstance(self.reader, dict) else self.reader

        class _GH:  # the read-only subset Memory uses
            base = "/repos/" + repo

            def get(self, path):
                return reader.get(path)
        gh = _GH()
        gh.repo = repo
        try:
            mem = Memory(gh, self.bot, self.key, trusted=set(trusted_ids))
            lessons = mem.read()
            out = {"status": "connected", "repository": repo, "volumes": mem.volumes(),
                   "trusted_reviewers": len(set(trusted_ids)),
                   "lessons": [{"text": l.text, "kind": l.kind, "status": l.status,
                                "confidence": l.confidence, "applies_to": l.applies_to[:10],
                                "evidence": {k: l.evidence.get(k) for k in ("issue", "pr", "rounds", "vendors")
                                             if k in l.evidence},
                                "task": l.task} for l in reversed(lessons)][:200]}
        except Exception as exc:
            return {"status": "unavailable", "lessons": [], "volumes": [], "repository": repo,
                    "reason": f"Reading memory from GitHub failed ({type(exc).__name__}); try again shortly."}
        self._memory_cache = (self.clock(), out)
        return out

    # -- actions -----------------------------------------------------------------
    def propose(self, action, summary, owner=None):
        token = secrets.token_urlsafe(18)
        with self._pending_lock:
            self._pending = {k: v for k, v in self._pending.items() if v["expires"] > self.clock()}
            self._pending[token] = {"action": action, "expires": self.clock() + 300, "summary": summary,
                                    "owner": owner}
        return {"token": token, "summary": summary, "kind": action["kind"]}

    def execute(self, token, reason="", owner=None):
        with self._pending_lock:
            pending = self._pending.get(token or "")
            if pending and pending.get("owner") is not None and pending["owner"] != owner:
                pending = None  # another session's confirmation: refuse, leave it in place
            else:
                self._pending.pop(token or "", None)
        if not pending or pending["expires"] < self.clock():
            raise PermissionError("That confirmation has expired or belongs to another session. Ask again.")
        action = pending["action"]
        kind = action["kind"]
        if kind == "master_stop":
            if self.centre is None:
                raise PermissionError("The control centre is not configured on this host")
            view = self.centre.view()
            result = self.centre.change({"master_stop": True}, reason or "Quadrahelm emergency stop",
                                        view["control"]["version"], actor="administrator via Quadrahelm")
            after = self.centre.view()["control"]["state"]
            if not after or not after.get("master_stop"):
                raise RuntimeError("The kill switch did not read back as on")
            pub = result.get("publication", {}).get("status")
            reach = ("and published to hosted runners" if pub == "confirmed" else
                     "but it is NOT published to hosted runners (" + str(pub) + ")")
            missions = ""
            if self.missions is not None:
                try:
                    n = self.missions.stop_all("administrator via Quadrahelm")
                    missions = f" {n} planned mission{'s' if n != 1 else ''} stopped."
                except Exception as exc:
                    missions = f" Stopping missions failed ({type(exc).__name__}); check them."
            self._log_action(action, "done")
            return {"ok": True, "message": f"Master kill switch is on, version {result['version']}, "
                                          f"{reach}.{missions}"}
        if kind == "dismiss_proposal":
            dismissed = list(self.events.get(DISMISSED_KEY, []) or [])
            if action["key"] not in dismissed:
                dismissed = (dismissed + [action["key"]])[-500:]
                self.events.put(DISMISSED_KEY, dismissed)
            self._log_action(action, "done")
            return {"ok": True, "message": "Dismissed. That suggestion won't be shown again."}
        if self.writer is None:
            raise PermissionError("GitHub writes are not configured on this host")
        number = action.get("number")
        if kind == "create_task":
            issue = self.writer.create(action["title"], action["body"], action["labels"])
            number = issue.get("number")
            if action.get("proposal"):
                # Approved: never offer the same suggestion again, even if the
                # label check below fails, so a retry cannot open a duplicate.
                dismissed = list(self.events.get(DISMISSED_KEY, []) or [])
                if action["proposal"] not in dismissed:
                    self.events.put(DISMISSED_KEY, (dismissed + [action["proposal"]])[-500:])
            try:
                check = self.writer.issue(number)
                labels = {l.get("name") for l in check.get("labels", [])}
            except Exception:
                check, labels = {}, set()
            if not set(action["labels"]) <= labels:
                # Never invite a retry that would open a duplicate issue.
                self._log_action(action, "created, labels unverified", number)
                return {"ok": False, "number": number, "url": issue.get("html_url"),
                        "message": f"Issue #{number} was created, but I could not confirm its labels "
                                   "(agent-task, ready), so the queue may not pick it up. Check it on "
                                   "GitHub rather than asking me again."}
            self._log_action(action, "done", number)
            return {"ok": True, "number": number, "url": check.get("html_url"),
                    "message": f"Created task #{number}, labelled {', '.join(sorted(labels))}. "
                               "The autonomous queue picks it up on its next wake."}
        if kind == "comment":
            posted = self.writer.comment(number, action["body"])
            if not posted.get("id"):
                raise RuntimeError("GitHub did not return the comment")
            self._log_action(action, "done", number)
            return {"ok": True, "number": number, "url": posted.get("html_url"),
                    "message": f"Posted your reply on #{number}. The runtime reads replies on its next wake."}
        if kind in ("add_label", "remove_label"):
            label = action["label"]
            continuing = kind == "remove_label" and label == "needs-human"
            if continuing:
                current = self.writer.issue(number)
                if not isinstance(current.get("labels"), list):
                    raise RuntimeError("Could not verify the current GitHub labels")
                if not any(l.get("name") == label for l in current["labels"]):
                    self._log_action(action, "already clear", number)
                    return {"ok": False, "number": number,
                            "message": f"#{number} already had this hold cleared. No change made. "
                                       "No worker start confirmed."}
                if current.get("state") == "closed" or "pull_request" in current:
                    raise PermissionError("This is no longer an open task.")
                if action.get("updated_at") and current.get("updated_at") != action["updated_at"]:
                    raise PermissionError("The issue changed. Refresh before deciding on the new hold.")
                blocker = self.continuation_blocker(current, action["project"], action.get("budget_failure"))
                if blocker:
                    return {"ok": False, "number": number, "message": blocker}
            replaced = [old for old in action.get("replace", []) if old in AGENT_LABELS and old != label]
            if kind == "add_label":
                # Choosing another agent replaces the earlier choice for that
                # role, so only one preference label is ever on the issue. Add
                # first: a failed add leaves the earlier choice in place.
                self.writer.add_label(number, label)
                for old in replaced:
                    self.writer.remove_label(number, old)
            else:
                self.writer.remove_label(number, label)
            check = self.writer.issue(number)
            labels = {l.get("name") for l in check.get("labels", [])}
            if (label in labels) != (kind == "add_label") or labels & set(replaced):
                raise RuntimeError("GitHub did not show the label change")
            if action.get("note"):
                self.writer.comment(number, action["note"])
            self._log_action(action, "done", number)
            if continuing:
                remaining = sorted(labels & set(HOLD_LABELS))
                note = ("Still held by " + ", ".join(remaining) + "." if remaining else
                        "The runtime must still check eligibility and available budget.")
                return {"ok": True, "number": number, "hold_cleared": True, "project": action["project"],
                        "confirmed_at": self.clock(), "issue_version": check.get("updated_at"),
                        "message": f"GitHub cleared the human hold on #{number}. {note} "
                                   "No worker start confirmed."}
            verb = "added to" if kind == "add_label" else "removed from"
            return {"ok": True, "number": number,
                    "message": f"Verified on GitHub: `{label}` {verb} #{number}."}
        raise PermissionError("Unknown action")

    def _log_action(self, action, outcome, number=None):
        self.events.add(f"command:{secrets.token_hex(8)}", self.clock(), "command." + action["kind"],
                        {"outcome": outcome, "summary": action.get("summary_text", "")},
                        action.get("project"), number or action.get("number"))


def configured_models(env=os.environ):
    pool = env.get("LEDGERSLAB_WORKFORCE_MODELS", "").strip()
    if pool:
        return [m.strip() for m in pool.split(",") if m.strip()]
    raw = (env.get("LEDGERSLAB") or "").strip()
    models = []
    if raw:
        try:
            models = list(json.loads(raw).get("models") or [])
        except (ValueError, AttributeError):
            models = []
    if not models:
        models = [m.strip() for m in env.get("LEDGERSLAB_PILOT_MODELS", "").split(",") if m.strip()]
    return [str(m) for m in models]


def default_event_path(state_path):
    explicit = os.environ.get("LEDGERSLAB_JARVIS_DB")
    if explicit:
        return explicit
    base = Path(state_path)
    return str(base.with_name(base.stem + "-jarvis.db")) if str(state_path) != ":memory:" else ":memory:"
