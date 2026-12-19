"""Natural-language missions turned into bounded, verifiable task plans.

A mission ("Continue building Caliber. Clear the eligible pull request backlog
first, then continue with eligible development tasks.") arrives from Quadrahelm,
Slack or the API. It is untrusted text: it selects *which* of a fixed set of
intents to run and in what order, and can never widen permissions, skip a
review, merge into a production branch or override the repository's rules.

The plan is built from the repository's profile and live backlog, so the same
code onboards any repository. Missions are stored per tenant, with an
append-only event history for replay and audit.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time

from .repo_profile import RepoProfile

INTENTS = (
    ("fix_tests", re.compile(r"\b(fail(?:ing|ed)?\s+tests?|tests?\s+(?:are\s+)?fail|red\s+(?:build|"
                             r"trunk|branch)|fix\s+(?:the\s+)?(?:build|ci))\b", re.I)),
    ("clear_backlog", re.compile(r"\b(backlog|outstanding\s+(?:pull\s+requests|prs)|clear\b.{0,40}"
                                 r"(?:pull\s+requests|prs)|review\s+(?:the\s+)?(?:open\s+)?"
                                 r"(?:pull\s+requests|prs))", re.I)),
    ("security_audit", re.compile(r"\bsecurity\s+(audit|review)|vulnerab", re.I)),
    ("build_next", re.compile(r"\b(continue\s+building|next\s+feature|roadmap|eligible\s+"
                              r"development\s+tasks|approved\s+(?:engineering\s+)?requirements|"
                              r"build\b|implement\b|improve\b)", re.I)),
)
DEFAULT_MAX_TASKS = 10
PLANNED, ACTIVE, IDLE, STOPPED = "planned", "active", "idle", "stopped"


def parse_intents(text: str) -> list[str]:
    """Intents in the order the mission asks for them. "X first" moves X to
    the front. Continuing to build always comes after clearing the backlog,
    because review steps take priority over new builds in a staged flow."""
    text = str(text or "")[:4000]
    found = []
    for name, pat in INTENTS:
        m = pat.search(text)
        if m:
            found.append((m.start(), name))
    order = [name for _, name in sorted(found)]
    if "clear_backlog" in order and "build_next" in order:
        order.remove("build_next")
        order.insert(order.index("clear_backlog") + 1, "build_next")
    if "fix_tests" in order:
        order.insert(0, order.pop(order.index("fix_tests")))
    return order


def plan_mission(text: str, profile: RepoProfile, backlog: dict,
                 max_tasks: int = DEFAULT_MAX_TASKS) -> dict:
    intents = parse_intents(text)
    max_tasks = max(1, min(int(max_tasks), 50))
    tasks, previous_phase = [], None
    clarifications = [g.question for g in profile.gaps if g.blocks == "writes"]
    if not intents:
        clarifications.append("What should Ledger's Lab do? Name an outcome such as clearing "
                              "the pull request backlog, fixing failing tests or building the "
                              "next feature.")

    def add(kind, ref, phase, reason):
        if len(tasks) >= max_tasks:
            return
        tid = f"t{len(tasks) + 1}"
        deps = [t["id"] for t in tasks if t["phase"] == previous_phase] if previous_phase else []
        tasks.append({"id": tid, "kind": kind, "ref": ref, "phase": phase,
                      "depends_on": deps, "reason": reason})

    steps = backlog.get("steps", [])
    for intent in intents:
        if intent == "fix_tests":
            for s in steps:
                if s["kind"] == "fix_trunk" or "red" in s["reason"]:
                    add(s["kind"], s["number"], intent, s["reason"])
        elif intent == "clear_backlog":
            for s in steps:
                if s["kind"] in ("finish_check", "improve") and not any(
                        t["ref"] == s["number"] for t in tasks):
                    add(s["kind"], s["number"], intent, s["reason"])
        elif intent == "build_next":
            for s in steps:
                if s["kind"] == "build":
                    add("build", s["number"], intent, s["reason"])
        elif intent == "security_audit":
            add("security_audit", None, intent, "read-only review; findings become issues")
        if any(t["phase"] == intent for t in tasks):
            previous_phase = intent
    final = profile.labels.get("final") or []
    if profile.flow == "staged-pr-review":
        merge = (f"hand off at `{final[0]}`; the repository's own merger merges" if final
                 else "hand off for human merge")
    else:
        merge = "merge verified work only into the development branch; humans promote"
    return {
        "repository": profile.repository,
        "intents": intents,
        "tasks": tasks,
        "max_tasks": max_tasks,
        "truncated": len(tasks) >= max_tasks,
        "development_branch": profile.development_branch,
        "writes_allowed": profile.can_write and not backlog.get("stopped") and not clarifications,
        "merges_allowed": profile.can_merge and not backlog.get("merges_blocked"),
        "merge_policy": merge,
        "clarifications": clarifications,
        "governance_gaps": [g.item for g in profile.gaps],
        "idle": not tasks,
    }


class MissionStore:
    """Per-tenant mission history. Open it on the tenant's own ``missions``
    path (``tenancy.tenant_paths``) so missions never share a database."""

    def __init__(self, path: str = ":memory:", clock=time.time):
        self.clock = clock
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS missions (id TEXT PRIMARY KEY, repository TEXT NOT NULL,
          text TEXT NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL, plan TEXT NOT NULL,
          created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS mission_events (seq INTEGER PRIMARY KEY AUTOINCREMENT,
          mission TEXT NOT NULL, ts REAL NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL,
          detail TEXT NOT NULL);
        CREATE TRIGGER IF NOT EXISTS mission_events_no_u BEFORE UPDATE ON mission_events
        BEGIN SELECT RAISE(ABORT, 'append-only'); END;
        CREATE TRIGGER IF NOT EXISTS mission_events_no_d BEFORE DELETE ON mission_events
        BEGIN SELECT RAISE(ABORT, 'append-only'); END;
        """)

    def _event(self, mission, actor, kind, **detail):
        self.db.execute("INSERT INTO mission_events(mission, ts, actor, kind, detail) "
                        "VALUES (?,?,?,?,?)", (mission, self.clock(), actor, kind,
                                               json.dumps(detail, sort_keys=True)))

    def submit(self, repository: str, text: str, actor: str, plan: dict) -> str:
        now = self.clock()
        mid = hashlib.sha256(f"{repository}\n{text}\n{now}".encode()).hexdigest()[:16]
        # A plan never starts by itself: the operator approves it in Quadrahelm (Missions.start).
        state = IDLE if plan.get("idle") else PLANNED
        with self._lock:
            self.db.execute("INSERT INTO missions VALUES (?,?,?,?,?,?,?,?)",
                            (mid, repository.lower(), str(text)[:4000], actor, state,
                             json.dumps(plan, sort_keys=True), now, now))
            self._event(mid, actor, "submitted", state=state, tasks=len(plan.get("tasks", [])))
        return mid

    def record(self, mission: str, actor: str, kind: str, **detail) -> None:
        with self._lock:
            self._event(mission, actor, kind, **detail)

    def set_state(self, mission: str, state: str, actor: str) -> None:
        if state not in (PLANNED, ACTIVE, IDLE, STOPPED):
            raise ValueError("invalid state")
        with self._lock:
            self.db.execute("UPDATE missions SET state=?, updated=? WHERE id=?",
                            (state, self.clock(), mission))
            self._event(mission, actor, f"state_{state}")

    def stop_all(self, actor: str) -> int:
        """Emergency stop for this tenant's missions."""
        with self._lock:
            ids = [r[0] for r in self.db.execute(
                "SELECT id FROM missions WHERE state IN (?,?)", (PLANNED, ACTIVE))]
        for mid in ids:
            self.set_state(mid, STOPPED, actor)
        return len(ids)

    def get(self, mission: str) -> dict | None:
        with self._lock:
            row = self.db.execute("SELECT * FROM missions WHERE id=?", (mission,)).fetchone()
            if row is None:
                return None
            events = [dict(r) for r in self.db.execute(
                "SELECT ts, actor, kind, detail FROM mission_events WHERE mission=? ORDER BY seq",
                (mission,))]
        d = dict(row)
        d["plan"] = json.loads(d["plan"])
        for e in events:
            e["detail"] = json.loads(e["detail"])
        d["events"] = events
        return d

    def list(self) -> list[dict]:
        with self._lock:
            rows = self.db.execute("SELECT id, repository, state, created, updated FROM missions "
                                   "ORDER BY created DESC").fetchall()
        return [dict(r) for r in rows]
