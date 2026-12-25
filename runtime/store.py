"""Durable task store: SQLite queue, expiring leases with fencing, audit log.

All state transitions run inside ``BEGIN IMMEDIATE`` transactions, so claims
remain atomic across threads and across processes sharing one database file.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable

# Workflow stages. Higher priority is dispatched first:
# finish-check (review:2) > improvement (review:1) > build (ready).
READY, REVIEW1, REVIEW2 = "ready", "review:1", "review:2"
AWAITING_CI, MERGE_READY, DONE = "awaiting:ci", "merge:ready", "done"
ACTIVE_STAGES = (READY, REVIEW1, REVIEW2)
# The pilot's red-team stage sits between review:1 and review:2. It lives in
# the signed journal (runtime/handover.py), not in this queue: here it leases
# as review:2, the read-only stage it precedes.
REDTEAM = "redteam"
PRIORITY = {REVIEW2: 3, REVIEW1: 2, READY: 1}
NEXT_STAGE = {READY: REVIEW1, REVIEW1: REVIEW2, REVIEW2: AWAITING_CI}

PASS, REJECT, ERROR = "pass", "reject", "error"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  key TEXT PRIMARY KEY,
  stage TEXT NOT NULL,
  head_sha TEXT,
  held INTEGER NOT NULL DEFAULT 0,
  needs_human INTEGER NOT NULL DEFAULT 0,
  depends_on TEXT NOT NULL DEFAULT '[]',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at REAL NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_expires REAL NOT NULL DEFAULT 0,
  fence INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS touches (
  key TEXT NOT NULL, peer TEXT NOT NULL, vendor TEXT NOT NULL,
  stage TEXT NOT NULL, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS touches_key ON touches(key);
CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ci (
  sha TEXT NOT NULL, name TEXT NOT NULL, conclusion TEXT NOT NULL,
  ts REAL NOT NULL, PRIMARY KEY (sha, name)
);
CREATE TABLE IF NOT EXISTS stops (scope TEXT PRIMARY KEY, reason TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, key TEXT,
  actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS spend (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, day TEXT NOT NULL,
  provider TEXT NOT NULL, model TEXT NOT NULL, task TEXT,
  reserved_usd REAL, actual_usd REAL, input_tokens INTEGER, output_tokens INTEGER,
  status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task TEXT NOT NULL, agent_id TEXT NOT NULL, function TEXT NOT NULL,
  provider TEXT NOT NULL, vendor TEXT NOT NULL, model TEXT NOT NULL, runner TEXT,
  started_at REAL NOT NULL, finished_at REAL, heartbeat_at REAL NOT NULL,
  outcome TEXT, steps INTEGER, tests_passed INTEGER, tool_calls INTEGER, prompt_version TEXT
);
CREATE TABLE IF NOT EXISTS invocations (
  spend_id INTEGER PRIMARY KEY REFERENCES spend(id),
  worker_run_id INTEGER REFERENCES worker_runs(id),
  response_model TEXT, duration_seconds REAL, status TEXT NOT NULL,
  cached_input_tokens INTEGER, reasoning_output_tokens INTEGER,
  provider_usage TEXT NOT NULL, pricing_version TEXT
);
"""


_STALE = object()


class StaleLease(Exception):
    """The lease expired or was superseded (fencing token mismatch)."""


@dataclass(frozen=True)
class Claim:
    key: str
    stage: str
    head_sha: str | None
    fence: int
    peer: str
    vendor: str
    expires: float


@dataclass(frozen=True)
class TaskView:
    key: str
    stage: str
    head_sha: str | None
    held: bool
    needs_human: bool
    attempts: int
    fence: int
    depends_on: tuple


class Store:
    def __init__(self, path: str = ":memory:", clock: Callable[[], float] = time.time,
                 lease_ttl: float = 600.0, max_attempts: int = 3,
                 backoff_base: float = 5.0, backoff_cap: float = 900.0):
        self.path = path
        self.clock = clock
        self.lease_ttl = lease_ttl
        self.max_attempts = max_attempts
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False,
                                  timeout=30)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    # -- transactions -----------------------------------------------------
    def _tx(self, fn):
        """One transaction. Re-entrant on the same thread: a _tx inside another
        joins it, so a caller can make several steps one atomic unit (#252 F2/F3)."""
        with self._lock:
            local = self.__dict__.setdefault("_tx_local", threading.local())
            if getattr(local, "depth", 0):
                local.depth += 1
                try:
                    return fn(self.db)
                finally:
                    local.depth -= 1
            local.depth = 1
            try:
                return self._tx_outer(fn)
            finally:
                local.depth = 0

    def _tx_outer(self, fn):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self.db)
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")
            return result

    def _audit(self, db, key, actor, action, **detail):
        db.execute("INSERT INTO audit(ts,key,actor,action,detail) VALUES (?,?,?,?,?)",
                   (self.clock(), key, actor, action, json.dumps(detail, sort_keys=True)))

    # -- deliveries -------------------------------------------------------
    def record_delivery(self, delivery_id: str) -> bool:
        """Return False if this webhook delivery was already processed."""
        def fn(db):
            cur = db.execute("INSERT OR IGNORE INTO deliveries(id,ts) VALUES (?,?)",
                             (delivery_id, self.clock()))
            return cur.rowcount == 1
        return self._tx(fn)

    # -- task upserts -----------------------------------------------------
    def upsert_task(self, key: str, stage: str = READY, head_sha: str | None = None,
                    depends_on: Iterable[str] = (), actor: str = "event") -> bool:
        """Create a task if missing. Returns True if created."""
        def fn(db):
            now = self.clock()
            cur = db.execute(
                "INSERT OR IGNORE INTO tasks(key,stage,head_sha,depends_on,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?)",
                (key, stage, head_sha, json.dumps(sorted(set(depends_on))), now, now))
            if cur.rowcount:
                self._audit(db, key, actor, "created", stage=stage, sha=head_sha)
                return True
            return False
        return self._tx(fn)

    def set_head(self, key: str, sha: str, actor: str = "event") -> None:
        """A new commit arrived. Evidence for older commits is stale, so any
        task past the first review returns to improvement and the active lease
        is invalidated by bumping the fencing token."""
        def fn(db):
            row = db.execute("SELECT * FROM tasks WHERE key=?", (key,)).fetchone()
            if row is None or row["head_sha"] == sha:
                return
            stage = row["stage"]
            leased = row["lease_owner"] is not None and row["lease_expires"] > self.clock()
            if stage in (READY, REVIEW1) and leased:
                # Commit pushed by the leaseholder of a producing stage.
                db.execute("UPDATE tasks SET head_sha=?, updated_at=? WHERE key=?",
                           (sha, self.clock(), key))
                self._audit(db, key, actor, "head_changed", sha=sha, stage=stage)
                return
            if stage in (REVIEW2, AWAITING_CI, MERGE_READY):
                stage = REVIEW1
            db.execute("UPDATE tasks SET head_sha=?, stage=?, fence=fence+1, lease_owner=NULL,"
                       " lease_expires=0, updated_at=? WHERE key=?",
                       (sha, stage, self.clock(), key))
            self._audit(db, key, actor, "head_changed", sha=sha, stage=stage)
        self._tx(fn)

    def set_hold(self, key: str, held: bool, actor: str = "human") -> None:
        def fn(db):
            db.execute("UPDATE tasks SET held=?, needs_human=CASE WHEN ? THEN needs_human ELSE 0 END,"
                       " fence=fence+1, lease_owner=NULL, lease_expires=0, updated_at=? WHERE key=?",
                       (int(held), int(held), self.clock(), key))
            self._audit(db, key, actor, "hold" if held else "release")
        self._tx(fn)

    def set_stage(self, key: str, stage: str, actor: str) -> None:
        def fn(db):
            db.execute("UPDATE tasks SET stage=?, fence=fence+1, lease_owner=NULL, lease_expires=0,"
                       " updated_at=? WHERE key=?", (stage, self.clock(), key))
            self._audit(db, key, actor, "stage", stage=stage)
        self._tx(fn)

    def restore(self, key: str, stage: str, head_sha: str | None,
                touches: list[tuple[str, str, str]], actor: str = "reconcile") -> None:
        """Rebuild a task from an external source of truth (handover markers
        on GitHub), replacing any local view of it."""
        def fn(db):
            now = self.clock()
            db.execute("DELETE FROM touches WHERE key=?", (key,))
            db.execute("INSERT OR IGNORE INTO tasks(key,stage,created_at,updated_at)"
                       " VALUES (?,?,?,?)", (key, stage, now, now))
            db.execute("UPDATE tasks SET stage=?, head_sha=?, fence=fence+1, lease_owner=NULL,"
                       " lease_expires=0, updated_at=? WHERE key=?", (stage, head_sha, now, key))
            for peer, vendor, st in touches:
                db.execute("INSERT INTO touches(key,peer,vendor,stage,ts) VALUES (?,?,?,?,?)",
                           (key, peer, vendor, st, now))
            self._audit(db, key, actor, "restored", stage=stage, sha=head_sha,
                        touches=len(touches))
        self._tx(fn)

    # -- stops ------------------------------------------------------------
    def stop(self, scope: str = "global", reason: str = "", actor: str = "human") -> None:
        def fn(db):
            db.execute("INSERT OR REPLACE INTO stops(scope,reason,ts) VALUES (?,?,?)",
                       (scope, reason, self.clock()))
            self._audit(db, None, actor, "stop", scope=scope, reason=reason)
        self._tx(fn)

    def resume(self, scope: str = "global", actor: str = "human") -> None:
        def fn(db):
            db.execute("DELETE FROM stops WHERE scope=?", (scope,))
            self._audit(db, None, actor, "resume", scope=scope)
        self._tx(fn)

    def stopped(self, *scopes: str) -> bool:
        scopes = ("global",) + scopes
        q = "SELECT 1 FROM stops WHERE scope IN (%s) LIMIT 1" % ",".join("?" * len(scopes))
        with self._lock:
            return self.db.execute(q, scopes).fetchone() is not None

    # -- claims -----------------------------------------------------------
    def claim(self, peer: str, vendor: str, keys: dict[str, int] | None = None,
              blocked=None) -> Claim | None:
        """Atomically lease the highest-priority eligible task for this peer.
        ``blocked(key)`` excludes tasks an administrator control has paused."""
        def fn(db):
            if db.execute("SELECT 1 FROM stops WHERE scope IN ('global',?,?)",
                          ("peer:" + peer, "vendor:" + vendor)).fetchone():
                return None
            now = self.clock()
            rows = db.execute(
                "SELECT * FROM tasks WHERE stage IN (?,?,?) AND held=0 AND needs_human=0"
                " AND next_attempt_at<=? AND (lease_owner IS NULL OR lease_expires<=?)"
                " AND key NOT IN (SELECT key FROM touches WHERE peer=? OR vendor=?)",
                (*ACTIVE_STAGES, now, now, peer, vendor)).fetchall()
            done = {r["key"] for r in db.execute("SELECT key FROM tasks WHERE stage=?", (DONE,))}
            eligible = [r for r in rows if (keys is None or r["key"] in keys)
                        and set(json.loads(r["depends_on"])) <= done
                        and not (blocked and blocked(r["key"]))]
            if not eligible:
                return None
            row = max(eligible, key=lambda r: (PRIORITY[r["stage"]], (keys or {}).get(r["key"], 0), -r["created_at"]))
            fence = row["fence"] + 1
            expires = now + self.lease_ttl
            db.execute("UPDATE tasks SET lease_owner=?, lease_expires=?, fence=?, updated_at=?"
                       " WHERE key=?", (peer, expires, fence, now, row["key"]))
            self._audit(db, row["key"], peer, "claim", stage=row["stage"], fence=fence,
                        vendor=vendor)
            return Claim(row["key"], row["stage"], row["head_sha"], fence, peer, vendor, expires)
        return self._tx(fn)

    def release(self, claim: Claim, reason: str) -> bool:
        """Give a lease back without consuming a retry attempt (administrator
        control). Work already pushed or recorded is untouched."""
        def fn(db):
            row = db.execute("SELECT lease_owner, fence FROM tasks WHERE key=?",
                             (claim.key,)).fetchone()
            if row is None or row["lease_owner"] != claim.peer or row["fence"] != claim.fence:
                return False
            db.execute("UPDATE tasks SET lease_owner=NULL, lease_expires=0, updated_at=?"
                       " WHERE key=?", (self.clock(), claim.key))
            self._audit(db, claim.key, claim.peer, "released_by_control", reason=reason[:200])
            return True
        return self._tx(fn)

    def owns_lease(self, key: str, peer: str | None, fence: int) -> bool:
        with self._lock:
            return self.db.execute(
                "SELECT 1 FROM tasks WHERE key=? AND lease_owner=? AND fence=? AND lease_expires>?",
                (key, peer, fence, self.clock())).fetchone() is not None

    def renew(self, claim: Claim) -> Claim:
        def fn(db):
            self._check_lease(db, claim)
            expires = self.clock() + self.lease_ttl
            db.execute("UPDATE tasks SET lease_expires=? WHERE key=?", (expires, claim.key))
            return Claim(claim.key, claim.stage, claim.head_sha, claim.fence, claim.peer,
                         claim.vendor, expires)
        return self._tx(fn)

    def _check_lease(self, db, claim: Claim):
        row = db.execute("SELECT * FROM tasks WHERE key=?", (claim.key,)).fetchone()
        if (row is None or row["lease_owner"] != claim.peer or row["fence"] != claim.fence
                or row["lease_expires"] <= self.clock()):
            raise StaleLease(claim.key)
        return row

    def complete(self, claim: Claim, outcome: str, sha: str | None = None,
                 summary: str = "", cost_usd: float = 0.0) -> str:
        """Record a peer's result under its lease. Returns the resulting stage.

        Evidence must refer to the commit the task is at (``sha``); results
        for a superseded commit or lease are rejected as stale.
        """
        def fn(db):
            row = self._check_lease(db, claim)
            now = self.clock()
            key = claim.key
            stopped = db.execute("SELECT 1 FROM stops WHERE scope IN ('global',?)",
                                 ("peer:" + claim.peer,)).fetchone()
            if stopped:
                db.execute("UPDATE tasks SET lease_owner=NULL, lease_expires=0 WHERE key=?", (key,))
                self._audit(db, key, claim.peer, "discarded_stopped", outcome=outcome)
                return row["stage"]
            if outcome == ERROR:
                attempts = row["attempts"] + 1
                delay = min(self.backoff_cap, self.backoff_base * 2 ** (attempts - 1))
                needs_human = int(attempts >= self.max_attempts)
                db.execute("UPDATE tasks SET attempts=?, next_attempt_at=?, needs_human=?,"
                           " lease_owner=NULL, lease_expires=0, updated_at=? WHERE key=?",
                           (attempts, now + delay, needs_human, now, key))
                self._audit(db, key, claim.peer, "error", attempts=attempts, retry_in=delay,
                            needs_human=bool(needs_human), summary=summary[:200])
                return row["stage"]
            # Build and improvement stages produce commits; the finish-check
            # must attest to exactly the current head commit.
            if claim.stage in (READY, REVIEW1):
                if not sha:
                    raise ValueError("result must name the commit it attests to")
                new_sha = sha
            else:
                if sha != row["head_sha"]:
                    db.execute("UPDATE tasks SET lease_owner=NULL, lease_expires=0 WHERE key=?",
                               (key,))
                    self._audit(db, key, claim.peer, "stale_evidence", claimed=sha,
                                head=row["head_sha"])
                    return _STALE
                new_sha = row["head_sha"]
            db.execute("INSERT INTO touches(key,peer,vendor,stage,ts) VALUES (?,?,?,?,?)",
                       (key, claim.peer, claim.vendor, claim.stage, now))
            if outcome == PASS:
                stage = NEXT_STAGE[claim.stage]
                if stage == AWAITING_CI and self._ci_state(db, new_sha) == "success":
                    stage = MERGE_READY
            elif outcome == REJECT:
                stage = REVIEW1 if claim.stage != READY else READY
            else:
                raise ValueError(f"unknown outcome {outcome!r}")
            db.execute("UPDATE tasks SET stage=?, head_sha=?, attempts=0, next_attempt_at=0,"
                       " lease_owner=NULL, lease_expires=0, updated_at=? WHERE key=?",
                       (stage, new_sha, now, key))
            self._audit(db, key, claim.peer, outcome, stage_from=claim.stage, stage_to=stage,
                        sha=new_sha, vendor=claim.vendor, cost_usd=round(cost_usd, 6),
                        summary=summary[:500])
            return stage
        result = self._tx(fn)
        if result is _STALE:
            raise StaleLease(f"{claim.key}: evidence is for a superseded commit")
        return result

    # -- CI evidence ------------------------------------------------------
    def _ci_state(self, db, sha: str | None) -> str:
        if not sha:
            return "missing"
        rows = db.execute("SELECT conclusion FROM ci WHERE sha=?", (sha,)).fetchall()
        if not rows:
            return "missing"
        conclusions = {r["conclusion"] for r in rows}
        if conclusions - {"success", "neutral", "skipped"}:
            return "failure"
        return "success"

    def record_ci(self, sha: str, name: str, conclusion: str, actor: str = "ci") -> None:
        """Commit-specific CI evidence. Success promotes awaiting tasks to
        merge:ready (human approval still required); failure returns them to
        improvement."""
        def fn(db):
            db.execute("INSERT OR REPLACE INTO ci(sha,name,conclusion,ts) VALUES (?,?,?,?)",
                       (sha, name, conclusion, self.clock()))
            state = self._ci_state(db, sha)
            for row in db.execute("SELECT key, stage FROM tasks WHERE head_sha=?", (sha,)).fetchall():
                if row["stage"] == AWAITING_CI and state == "success":
                    new = MERGE_READY
                elif row["stage"] in (AWAITING_CI, MERGE_READY) and state == "failure":
                    new = REVIEW1
                else:
                    continue
                db.execute("UPDATE tasks SET stage=?, updated_at=? WHERE key=?",
                           (new, self.clock(), row["key"]))
                self._audit(db, row["key"], actor, "ci", sha=sha, state=state, stage=new)
        self._tx(fn)

    # -- reads ------------------------------------------------------------
    def task(self, key: str) -> TaskView | None:
        with self._lock:
            r = self.db.execute("SELECT * FROM tasks WHERE key=?", (key,)).fetchone()
        if r is None:
            return None
        return TaskView(r["key"], r["stage"], r["head_sha"], bool(r["held"]),
                        bool(r["needs_human"]), r["attempts"], r["fence"],
                        tuple(json.loads(r["depends_on"])))

    def tasks(self) -> list[TaskView]:
        with self._lock:
            keys = [r[0] for r in self.db.execute("SELECT key FROM tasks ORDER BY created_at")]
        return [self.task(k) for k in keys]

    def touches(self, key: str) -> list[tuple[str, str, str]]:
        with self._lock:
            return [(r["peer"], r["vendor"], r["stage"]) for r in self.db.execute(
                "SELECT * FROM touches WHERE key=? ORDER BY ts", (key,))]

    def audit_log(self, key: str | None = None) -> list[dict]:
        with self._lock:
            if key is None:
                rows = self.db.execute("SELECT * FROM audit ORDER BY seq").fetchall()
            else:
                rows = self.db.execute("SELECT * FROM audit WHERE key=? ORDER BY seq",
                                       (key,)).fetchall()
        return [{"seq": r["seq"], "ts": r["ts"], "key": r["key"], "actor": r["actor"],
                 "action": r["action"], **json.loads(r["detail"])} for r in rows]

    def next_wakeup(self) -> float | None:
        """Earliest future time a retry or lease expiry could make work
        eligible, or None if nothing is pending."""
        now = self.clock()
        with self._lock:
            r = self.db.execute(
                "SELECT MIN(t) FROM (SELECT lease_expires AS t FROM tasks WHERE lease_owner IS"
                " NOT NULL UNION ALL SELECT next_attempt_at FROM tasks WHERE stage IN (?,?,?)"
                " AND held=0 AND needs_human=0) WHERE t>?", (*ACTIVE_STAGES, now)).fetchone()
        return r[0]
