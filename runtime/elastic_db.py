"""Shared database for elastic EAMAOL: workers on many machines, one queue.

``runtime/elastic.py`` keeps its queue in the runtime's SQLite store, where
``BEGIN IMMEDIATE`` serialises every claim. That holds across threads and
processes on one machine, not across machines. This module adds:

* ``PgStore``: the slice of ``runtime.store.Store`` that the elastic queue
  uses (``_tx``, ``_audit``, ``stop``, ``resume``, ``stopped``, ``db``,
  ``clock``, ``lease_ttl``, ``_lock``), backed by Postgres. Every write
  transaction takes one transaction-scoped advisory lock first, so queue
  transitions are serialised across every machine exactly as ``BEGIN
  IMMEDIATE`` serialises them on one: the same claim, fencing, expiry,
  idempotency and stop-switch logic runs unchanged on both backends.
  Locks are released at commit or rollback, including when a worker dies
  (Postgres ends its session), so a crashed machine never wedges the queue.
* ``WeeklyLedger`` and ``LedgeredQueue``: a weekly spending ledger in the same
  database. Before a claim, the agent's whole allowance is reserved against
  the weekly ceiling in one locked transaction; the claim is refused if it
  does not fit. A known charge settles the reservation; an unknown one, or a
  lost lease, stays counted at the full allowance (unknown is never zero).
  However many machines run, elastic agents together never commit more than
  the ceiling. A lease that runs into a new week must fit that week too before
  its next paid call, or it stops.
* ``open_queue``: picks the backend. ``LEDGERSLAB_ELASTIC_DB_URL`` set means
  Postgres plus the ledger; unset means today's SQLite file, unchanged.

Why one advisory lock and not ``SELECT ... FOR UPDATE SKIP LOCKED``: a claim's
eligibility reads other rows too (which vendors built or checked the
sub-task, which dependencies are done, the stop switches). Row locks on the
candidate rows alone would let two machines read the same history and both
pass a check that only one should. A whole-queue lock keeps the guarantees
identical to SQLite's. Each transaction holds it for a few milliseconds, which
is room for hundreds of claims a second; workers spend minutes per claim on
model calls, so thousands of workers fit. If that ever becomes the limit, the
lock can be split per task, since every check is per task.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from .elastic import Cancelled, ElasticQueue, SubClaim, allowance

DB_URL_ENV = "LEDGERSLAB_ELASTIC_DB_URL"
# One advisory lock key for the whole elastic queue ("LLELASTC").
LOCK_KEY = 0x4C4C454C41535443 & 0x7FFFFFFFFFFFFFFF

PG_BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS stops (scope TEXT PRIMARY KEY, reason TEXT, ts DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS audit (
  seq BIGSERIAL PRIMARY KEY, ts DOUBLE PRECISION NOT NULL, key TEXT,
  actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_runs (
  id BIGSERIAL PRIMARY KEY,
  task TEXT NOT NULL, agent_id TEXT NOT NULL, function TEXT NOT NULL,
  provider TEXT NOT NULL, vendor TEXT NOT NULL, model TEXT NOT NULL, runner TEXT,
  started_at DOUBLE PRECISION NOT NULL, finished_at DOUBLE PRECISION,
  heartbeat_at DOUBLE PRECISION NOT NULL, outcome TEXT, steps INTEGER,
  tests_passed INTEGER, tool_calls INTEGER, prompt_version TEXT
);
"""

LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS elastic_week (
  week TEXT PRIMARY KEY, cap_usd REAL NOT NULL CHECK (cap_usd > 0),
  reserved_usd REAL NOT NULL DEFAULT 0 CHECK (reserved_usd > -0.000001),
  spent_usd REAL NOT NULL DEFAULT 0 CHECK (spent_usd >= 0),
  unknown_usd REAL NOT NULL DEFAULT 0 CHECK (unknown_usd >= 0)
);
CREATE TABLE IF NOT EXISTS elastic_reservations (
  id TEXT PRIMARY KEY, week TEXT NOT NULL,
  usd REAL NOT NULL CHECK (usd > 0 AND usd < 1e9), task TEXT, sid TEXT,
  fence INTEGER, state TEXT NOT NULL, created_at REAL NOT NULL, settled_at REAL
);
CREATE INDEX IF NOT EXISTS elastic_reservations_claim ON elastic_reservations(task, sid, fence);
"""


# -- SQL dialect -------------------------------------------------------------
_REAL = re.compile(r"\bREAL\b")
_AUTO = re.compile(r"\bINTEGER PRIMARY KEY AUTOINCREMENT\b")
_IGNORE = re.compile(r"^\s*INSERT OR IGNORE INTO\b", re.I)
_REPLACE_STOPS = re.compile(r"^\s*INSERT OR REPLACE INTO stops\b", re.I)
_RETURNING = re.compile(r"^\s*INSERT INTO worker_runs\b", re.I)


def translate(sql: str) -> str:
    """SQLite's spelling of the queue's statements, in Postgres's.

    The statements are the runtime's own constants: ``?`` only ever appears
    as a parameter, never inside a string literal, so the swap is exact."""
    s = _AUTO.sub("BIGSERIAL PRIMARY KEY", sql)
    s = _REAL.sub("DOUBLE PRECISION", s)
    if _REPLACE_STOPS.match(s):
        s = _REPLACE_STOPS.sub("INSERT INTO stops", s) + \
            " ON CONFLICT (scope) DO UPDATE SET reason=EXCLUDED.reason, ts=EXCLUDED.ts"
    elif _IGNORE.match(s):
        s = _IGNORE.sub("INSERT INTO", s) + " ON CONFLICT DO NOTHING"
    elif _RETURNING.match(s):
        s += " RETURNING id"
    return s.replace("%", "%%").replace("?", "%s")


class Row(tuple):
    """A result row read by position or by column name, like ``sqlite3.Row``."""

    def __new__(cls, names, values):
        row = super().__new__(cls, values)
        row._names = names
        return row

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return tuple.__getitem__(self, self._names.index(key))
            except ValueError:
                raise IndexError(f"no such column: {key}") from None
        return tuple.__getitem__(self, key)

    def keys(self):
        return list(self._names)


def _row_factory(cursor):
    names = [d.name for d in cursor.description] if cursor.description else []
    return lambda values: Row(names, values)


class _Cursor:
    def __init__(self, cur, returning: bool):
        self._cur = cur
        self.rowcount = cur.rowcount
        self.lastrowid = None
        self._first = None
        if returning:
            row = cur.fetchone()
            self.lastrowid = row[0] if row else None

    def fetchone(self):
        return self._cur.fetchone() if self._cur.description else None

    def fetchall(self):
        return self._cur.fetchall() if self._cur.description else []

    def __iter__(self):
        return iter(self.fetchall())


class _Conn:
    """What the queue's code calls ``db``: ``execute`` with ``?`` parameters
    and ``executescript``, over one Postgres connection."""

    def __init__(self, conn, store: "PgStore"):
        self._conn = conn
        self._store = store

    def execute(self, sql: str, params=()):
        cur = self._conn.cursor(row_factory=_row_factory)
        cur.execute(translate(sql), tuple(params))
        return _Cursor(cur, bool(_RETURNING.match(sql)))

    def executescript(self, script: str):
        # Schema creation from many machines at once: serialise it, so two
        # CREATE TABLE IF NOT EXISTS never race on Postgres's catalogue.
        def fn(db):
            for stmt in (s.strip() for s in script.split(";")):
                if stmt:
                    db.execute(stmt)
        self._store._tx(fn)


class PgStore:
    def __init__(self, url: str, clock: Callable[[], float] = time.time,
                 lease_ttl: float = 600.0, connect=None):
        if connect is None:
            try:
                import psycopg
            except ImportError as exc:  # pragma: no cover - depends on the machine
                raise RuntimeError("the shared elastic database needs psycopg: "
                                   "pip install -r requirements-pool.txt") from exc
            connect = psycopg.connect
        self.clock = clock               # the URL (with its password) is never kept (#252 N1)
        self.lease_ttl = lease_ttl
        self._lock = threading.RLock()
        self._pg = connect(url, autocommit=True)
        self.db = _Conn(self._pg, self)
        self.db.executescript(PG_BASE_SCHEMA)

    def _tx(self, fn):
        """One transaction under the queue's advisory lock. Re-entrant on the
        same thread: a _tx inside another joins it, so several steps commit or
        roll back together (#252 F2/F3)."""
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
                with self._pg.transaction():
                    self._pg.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
                    return fn(self.db)
            finally:
                local.depth = 0

    def _audit(self, db, key, actor, action, **detail):
        db.execute("INSERT INTO audit(ts,key,actor,action,detail) VALUES (?,?,?,?,?)",
                   (self.clock(), key, actor, action, json.dumps(detail, sort_keys=True)))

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

    def close(self) -> None:
        self._pg.close()


# -- the weekly ledger -------------------------------------------------------
def week_of(ts: float) -> str:
    """The ledger's week: Monday 00:00 UTC, the same reset as the agents'
    OpenRouter key."""
    day = datetime.fromtimestamp(ts, timezone.utc).date()
    return (day - timedelta(days=day.weekday())).isoformat()


class WeeklyLedger:
    def __init__(self, store, cap_usd: float):
        if cap_usd is None or not math.isfinite(cap_usd) or cap_usd <= 0:
            raise ValueError("a positive weekly ceiling is required for the shared ledger")
        self.store = store
        self.cap_usd = float(cap_usd)
        with store._lock:
            if hasattr(store.db, "executescript"):
                store.db.executescript(LEDGER_SCHEMA)

    def _week(self, db, week: str):
        # The ceiling a week runs under is the lowest any participant asserted:
        # lowering it takes effect at once, raising it never loosens a week
        # that has already started.
        db.execute("INSERT OR IGNORE INTO elastic_week(week,cap_usd) VALUES (?,?)",
                   (week, self.cap_usd))
        db.execute("UPDATE elastic_week SET cap_usd=? WHERE week=? AND cap_usd>?",
                   (self.cap_usd, week, self.cap_usd))
        return db.execute("SELECT * FROM elastic_week WHERE week=?", (week,)).fetchone()

    def _hold(self, db, rid: str, usd: float, now: float) -> bool:
        week = week_of(now)
        row = self._week(db, week)
        committed = row["reserved_usd"] + row["spent_usd"] + row["unknown_usd"]
        if committed + usd > row["cap_usd"] + 1e-9:
            self.store._audit(db, None, "elastic", "weekly_ceiling", week=week,
                              committed=round(committed, 4), asked=usd, cap=row["cap_usd"])
            return False
        db.execute("UPDATE elastic_week SET reserved_usd=reserved_usd+? WHERE week=?", (usd, week))
        db.execute("INSERT INTO elastic_reservations(id,week,usd,state,created_at)"
                   " VALUES (?,?,?,?,?)", (rid, week, usd, "open", now))
        return True

    def reserve(self, rid: str, usd: float) -> bool:
        """Hold ``usd``, a finite amount above zero (ValueError otherwise, with
        nothing written), against this week's ceiling."""
        usd = allowance(usd)
        return self.store._tx(lambda db: self._hold(db, rid, usd, self.store.clock()))

    def carry(self, claim: SubClaim) -> bool:
        """Before a paid call: is this lease's allowance held in the week the
        call is made in? A lease from an earlier week is held again, in full,
        in the new one, and stays counted in full in the old one, because what
        it spent on each side of midnight is not known. False when it does not
        fit (or has no reservation): nothing more may be spent on it."""
        def fn(db):
            now = self.store.clock()
            row = db.execute("SELECT * FROM elastic_reservations WHERE task=? AND sid=? AND fence=?"
                             " AND state='open'", (claim.task, claim.sid, claim.fence)).fetchone()
            if row is None:
                return False
            week = week_of(now)
            if row["week"] == week:
                return True
            rid = f"{row['id']}@{week}"
            if not self._hold(db, rid, row["usd"], now):
                return False
            db.execute("UPDATE elastic_reservations SET task=?, sid=?, fence=? WHERE id=?",
                       (claim.task, claim.sid, claim.fence, rid))
            db.execute("UPDATE elastic_week SET reserved_usd=reserved_usd-?, unknown_usd=unknown_usd+?"
                       " WHERE week=?", (row["usd"], row["usd"], row["week"]))
            db.execute("UPDATE elastic_reservations SET state='carried', settled_at=? WHERE id=?",
                       (now, row["id"]))
            self.store._audit(db, claim.task, claim.agent, "weekly_carry", sid=claim.sid,
                              fence=claim.fence, usd=row["usd"], old=row["week"], new=week)
            return True
        return self.store._tx(fn)

    def attach(self, rid: str, claim: SubClaim) -> None:
        def fn(db):
            db.execute("UPDATE elastic_reservations SET task=?, sid=?, fence=? WHERE id=?",
                       (claim.task, claim.sid, claim.fence, rid))
        self.store._tx(fn)

    def release(self, rid: str) -> None:
        """The claim did not happen: give the allowance back."""
        def fn(db):
            row = db.execute("SELECT * FROM elastic_reservations WHERE id=? AND state='open'",
                             (rid,)).fetchone()
            if row is None:
                return
            db.execute("UPDATE elastic_week SET reserved_usd=reserved_usd-? WHERE week=?",
                       (row["usd"], row["week"]))
            db.execute("UPDATE elastic_reservations SET state='released', settled_at=? WHERE id=?",
                       (self.store.clock(), rid))
        self.store._tx(fn)

    def settle(self, claim: SubClaim, spent_usd: float | None) -> None:
        """Idempotent: a claim's reservation settles once. A known charge
        replaces the reservation; an unknown one keeps the whole allowance."""
        if spent_usd is not None and (not math.isfinite(spent_usd) or spent_usd < 0):
            raise ValueError("spent_usd must be a known non-negative amount or None")

        def fn(db):
            row = db.execute("SELECT * FROM elastic_reservations WHERE task=? AND sid=? AND fence=?"
                             " AND state='open'", (claim.task, claim.sid, claim.fence)).fetchone()
            if row is None:
                return
            known = spent_usd is not None
            db.execute("UPDATE elastic_week SET reserved_usd=reserved_usd-?, spent_usd=spent_usd+?,"
                       " unknown_usd=unknown_usd+? WHERE week=?",
                       (row["usd"], spent_usd if known else 0.0, 0.0 if known else row["usd"],
                        row["week"]))
            db.execute("UPDATE elastic_reservations SET state=?, settled_at=? WHERE id=?",
                       ("settled" if known else "unknown", self.store.clock(), row["id"]))
        self.store._tx(fn)

    def totals(self, ts: float | None = None) -> dict:
        week = week_of(self.store.clock() if ts is None else ts)
        with self.store._lock:
            row = self.store.db.execute("SELECT * FROM elastic_week WHERE week=?", (week,)).fetchone()
        if row is None:
            return {"week": week, "cap_usd": self.cap_usd, "reserved_usd": 0.0,
                    "spent_usd": 0.0, "unknown_usd": 0.0}
        return {"week": week, "cap_usd": row["cap_usd"], "reserved_usd": round(row["reserved_usd"], 6),
                "spent_usd": round(row["spent_usd"], 6), "unknown_usd": round(row["unknown_usd"], 6)}


class LedgeredQueue(ElasticQueue):
    """The elastic queue with every claim's allowance reserved first against
    the shared weekly ceiling. A reservation whose agent is lost (its lease
    taken over) is never settled, so it stays counted at its worst case."""

    def __init__(self, store, ledger: WeeklyLedger, **kw):
        super().__init__(store, **kw)
        self.ledger = ledger
        self._n = 0
        self._n_lock = threading.Lock()

    def _rid(self, agent: str) -> str:
        with self._n_lock:
            self._n += 1
            return f"{agent}:{os.getpid()}:{time.time_ns()}:{self._n}"

    def claim(self, agent, vendor, model, *, task=None, reserve_usd=None, runner="local runtime"):
        from .elastic import MIN_AGENT_RESERVE_USD
        reserve_usd = MIN_AGENT_RESERVE_USD if reserve_usd is None else reserve_usd
        rid = self._rid(agent)

        # One transaction (#252 F2): the weekly reservation, the claim and the
        # reservation's binding to the lease commit together under the queue's
        # lock, so a cancel or a crash can never fall between them.
        def fn(db):
            if not self.ledger.reserve(rid, reserve_usd):
                return None
            claim = super(LedgeredQueue, self).claim(agent, vendor, model, task=task,
                                                     reserve_usd=reserve_usd, runner=runner)
            if claim is None:
                self.ledger.release(rid)
                return None
            self.ledger.attach(rid, claim)
            return claim
        return self.store._tx(fn)

    def heartbeat(self, claim):
        """Every worker beats before each paid call, so this is also where a
        lease that has run into a new week is held against that week's ceiling,
        or stopped before it spends."""
        renewed = super().heartbeat(claim)
        if not self.ledger.carry(renewed):
            raise Cancelled(f"{claim.task}#{claim.sid}: no room under this week's ceiling")
        return renewed

    def complete(self, claim, outcome, *, spent_usd, **kw):
        def fn(db):                                       # one transaction (#252 N3)
            stage = super(LedgeredQueue, self).complete(claim, outcome, spent_usd=spent_usd, **kw)
            self.ledger.settle(claim, spent_usd)
            return stage
        return self.store._tx(fn)

    def release_unstarted(self, claim, reason="budget refused"):
        """Nothing ran (#250 R2-F5): the weekly reservation is given back whole."""
        def fn(db):                                       # one transaction (#252 N3)
            super(LedgeredQueue, self).release_unstarted(claim, reason)
            self.ledger.settle(claim, 0.0)
        self.store._tx(fn)

    def cancel(self, task, reason="", actor="human"):
        """Cancel settles every open lease at its worst case (#250 R2-F3); so
        does the weekly ledger, so a worker that never reports leaves no
        reservation open."""
        # One transaction (#252 F3): the open leases are read, cancelled and
        # settled under the queue's lock, so a claim made meanwhile can't slip
        # between the read and the cancel and keep its reservation open.
        def fn(db):
            open_ = [tuple(r) for r in db.execute(
                "SELECT sid, fence FROM elastic_agents WHERE task=? AND finished_at IS NULL", (task,))]
            super(LedgeredQueue, self).cancel(task, reason, actor)
            for sid, fence in open_:
                self.ledger.settle(SubClaim(task, sid, "", fence, "", "", "", 0, 0), None)
        self.store._tx(fn)

    def abandon(self, claim, *, spent_usd, outcome="cancelled"):
        """A stopped or cancelled lease (#250 R1-F7) settles its weekly
        reservation too: a known spend frees the rest, an unknown one keeps
        the full allowance counted."""
        def fn(db):                                       # one transaction (#252 N3)
            super(LedgeredQueue, self).abandon(claim, spent_usd=spent_usd, outcome=outcome)
            self.ledger.settle(claim, spent_usd)
        self.store._tx(fn)


# -- choosing the backend ----------------------------------------------------
def db_url(env=os.environ) -> str | None:
    url = (env.get(DB_URL_ENV) or "").strip()
    if not url:
        return None
    if not url.startswith(("postgres://", "postgresql://")):
        raise ValueError(f"{DB_URL_ENV} must be a postgres:// or postgresql:// URL")
    return url


def open_store(local_store, env=os.environ):
    """Where the workers' queue and stop switches live: the shared database when
    one is set, else the local store."""
    url = db_url(env)
    return local_store if url is None else PgStore(url, lease_ttl=local_store.lease_ttl)


def open_queue(local_store, *, weekly_cap_usd: float | None, env=os.environ, **kw):
    """The queue every elastic command should use. Without a shared database
    it is today's queue on the local SQLite store. With one, it is the same
    queue on Postgres, ledgered against the weekly ceiling."""
    store = open_store(local_store, env)
    if store is local_store:
        return ElasticQueue(local_store, **kw)
    return LedgeredQueue(store, WeeklyLedger(store, weekly_cap_usd), **kw)
