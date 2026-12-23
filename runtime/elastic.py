"""EAMAOL elastic layer: split one task into sub-tasks, size the team by the
task's complexity, and let any number of workers pull the sub-tasks safely.

This sits on top of the existing runtime (``runtime/store.py`` for the durable
queue and stop switches, ``runtime/budget.py`` for paid-call reservations,
``runtime/workforce.py`` for the task budget). It adds:

* ``decompose``: a deterministic planner. A task's listed items become
  sub-tasks; two items that name the same file are ordered, so their changes
  never race. No model is called.
* ``size_team``: how many agents work at once. It follows the measured
  complexity (sub-tasks, files, size label) and is bounded by the runner's
  slots and by the task's own budget. Budgets are split, never raised.
* ``ElasticQueue``: sub-task leases with fencing, heartbeats, expiry recovery,
  bounded retries, idempotent completion, cancellation and the existing stop
  switches. Every sub-task passes build -> review -> red team -> verify, and a
  vendor that built a sub-task never checks it, nor checks it twice.
* ``GithubMatrixRunner`` and ``WorkerPoolRunner``: where the agents run. The
  first is today's GitHub Actions matrix, capped by GitHub's concurrent-job
  limit (a setting) with the rest queued. The second is a pool of long-lived
  workers (for example Render background workers) that each run
  ``worker_loop``. Nothing here creates a service or spends money.
* ``integrate``: merge-back. Finished sub-task branches are merged in
  dependency order into one integration branch; a conflict sends that
  sub-task back to be rebuilt on top of the others. The combined branch then
  goes through the existing review, red team and QA pipeline as one PR.
* ``snapshot``: what the Control Tower shows. Each agent also writes a
  ``worker_runs`` row, which the Tower already reads, so agents appear live.

Unknown spend is never counted as zero: a sub-task with an unknown charge is
reserved at its worst case until a known charge settles it.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .store import Store, StaleLease
from .workforce import task_budget, task_size

BUILD, REVIEW, REDTEAM, VERIFY = "build", "review", "redteam", "verify"
ROLES = (BUILD, REVIEW, REDTEAM, VERIFY)
CHECK_ROLES = (REVIEW, REDTEAM, VERIFY)
DONE, FAILED, CANCELLED = "done", "failed", "cancelled"
NEXT = {BUILD: REVIEW, REVIEW: REDTEAM, REDTEAM: VERIFY, VERIFY: DONE}
# Later roles first: finishing work frees budget and slots sooner.
PRIORITY = {VERIFY: 4, REDTEAM: 3, REVIEW: 2, BUILD: 1}
# The Control Tower's names for an agent's function.
TOWER_FUNCTION = {BUILD: "build", REVIEW: "improve", REDTEAM: "redteam", VERIFY: "verify"}
PASS, REJECT, ERROR = "pass", "reject", "error"

MAX_SUBTASKS = 64          # one task never fans out further than this
INTEGRATION_SHARE = 0.25   # of the task budget, kept for the combined PR's pipeline
MIN_AGENT_RESERVE_USD = 0.25
DEFAULT_GHA_MAX_JOBS = 20  # GitHub's concurrent-job limit on AJ's plan; a setting
GHA_JOBS_ENV = "LEDGERSLAB_GHA_MAX_JOBS"
POOL_ENV = "LEDGERSLAB_WORKER_POOL"          # e.g. "render"; unset = no pool
POOL_MAX_ENV = "LEDGERSLAB_WORKER_POOL_MAX"  # most workers the pool may run

_ITEM = re.compile(r"^[ \t]*(?:[-*][ \t]+(?:\[[ xX]\][ \t]+)?|\d+[.)][ \t]+)(.+?)[ \t]*$", re.M)
_PATH = re.compile(r"`?((?:[\w.-]+/)*[\w-]+\.(?:py|js|ts|tsx|jsx|md|yml|yaml|json|toml|css|html|sql|sh))`?")
_AFTER = re.compile(r"\bafter (?:item|step) (\d+)\b", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS elastic_subtasks (
  task TEXT NOT NULL, sid TEXT NOT NULL, title TEXT NOT NULL,
  paths TEXT NOT NULL, depends_on TEXT NOT NULL,
  stage TEXT NOT NULL, owner TEXT, vendor TEXT, lease_expires REAL NOT NULL DEFAULT 0,
  fence INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
  budget_usd REAL NOT NULL, spent_usd REAL NOT NULL DEFAULT 0,
  unknown_calls INTEGER NOT NULL DEFAULT 0, unknown_usd REAL NOT NULL DEFAULT 0,
  branch TEXT, head_sha TEXT, last_fence INTEGER, last_result TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (task, sid)
);
CREATE TABLE IF NOT EXISTS elastic_touches (
  task TEXT NOT NULL, sid TEXT NOT NULL, role TEXT NOT NULL, vendor TEXT NOT NULL,
  agent TEXT NOT NULL, ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS elastic_touches_sub ON elastic_touches(task, sid);
CREATE TABLE IF NOT EXISTS elastic_agents (
  agent_id TEXT NOT NULL, task TEXT NOT NULL, sid TEXT NOT NULL, role TEXT NOT NULL,
  vendor TEXT NOT NULL, model TEXT NOT NULL, runner TEXT NOT NULL, fence INTEGER NOT NULL,
  worker_run_id INTEGER, reserve_usd REAL NOT NULL DEFAULT 0, started_at REAL NOT NULL, heartbeat_at REAL NOT NULL,
  finished_at REAL, outcome TEXT, spent_usd REAL, spend_known INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (task, sid, fence)
);
"""


# -- planning ---------------------------------------------------------------
@dataclass(frozen=True)
class SubTask:
    sid: str
    title: str
    paths: tuple = ()
    depends_on: tuple = ()


@dataclass(frozen=True)
class TeamPlan:
    task: str
    subtasks: tuple
    complexity: dict
    agents: int                 # agents working at once on this task
    budget_usd: float           # the task's own budget, unchanged
    per_subtask_usd: float
    integration_usd: float
    limited_by: str             # "complexity", "runner", "budget" or "weekly"
    roles_total: int            # every role slot the task will need, start to end


def decompose(issue: dict) -> list[SubTask]:
    """Deterministic: each listed item in the issue becomes a sub-task. An item
    naming a file another earlier item names waits for it; "after item N"
    adds an explicit dependency. No items: one sub-task for the whole task."""
    body = issue.get("body") or ""
    items = [m.group(1).strip() for m in _ITEM.finditer(body)]
    items = [i for i in items if len(i) >= 3][:MAX_SUBTASKS]
    if not items:
        title = (issue.get("title") or "task").strip()[:200]
        return [SubTask("s1", title, tuple(sorted(set(_PATH.findall(body)))))]
    out: list[SubTask] = []
    last_owner: dict[str, str] = {}
    for n, text in enumerate(items, start=1):
        sid = f"s{n}"
        paths = tuple(sorted(set(_PATH.findall(text))))
        deps = {last_owner[p] for p in paths if p in last_owner}
        for ref in _AFTER.findall(text):
            if 1 <= int(ref) < n:
                deps.add(f"s{int(ref)}")
        for p in paths:
            last_owner[p] = sid
        out.append(SubTask(sid, text[:200], paths, tuple(sorted(deps, key=lambda s: int(s[1:])))))
    return out


def width(subtasks: Iterable[SubTask]) -> int:
    """The most sub-tasks that can be in progress at once: the largest
    dependency level (sub-tasks whose longest chain of prerequisites is the
    same length never wait on each other)."""
    subtasks = list(subtasks)
    level: dict[str, int] = {}
    for s in subtasks:  # decompose orders dependencies before dependants
        level[s.sid] = 1 + max((level.get(d, 0) for d in s.depends_on), default=0)
    counts: dict[int, int] = {}
    for v in level.values():
        counts[v] = counts.get(v, 0) + 1
    return max(counts.values(), default=1)


def complexity(issue: dict, subtasks: list[SubTask]) -> dict:
    paths = {p for s in subtasks for p in s.paths}
    return {"size": task_size(issue), "subtasks": len(subtasks), "files": len(paths),
            "parallel_width": width(subtasks),
            "chain": max(1, len(subtasks) - width(subtasks) + 1) if subtasks else 1}


def size_team(issue: dict, *, task_key: str, slots: int, weekly_remaining_usd: float | None,
              reserve_per_agent_usd: float = MIN_AGENT_RESERVE_USD,
              subtasks: list[SubTask] | None = None) -> TeamPlan:
    """How many agents work at once. Complexity sets the demand; the runner's
    slots, the task's own budget and the weekly remainder bound it. The task
    budget is the one ``workforce.task_budget`` already gives: it is split
    across sub-tasks, never raised."""
    subtasks = subtasks if subtasks is not None else decompose(issue)
    comp = complexity(issue, subtasks)
    budget = task_budget(issue)
    integration = round(budget * INTEGRATION_SHARE, 4)
    per = round((budget - integration) / max(1, len(subtasks)), 4)
    demand = comp["parallel_width"]
    bounds = {"complexity": demand, "runner": max(0, int(slots)),
              "budget": int((budget - integration) // max(reserve_per_agent_usd, 1e-9))}
    if weekly_remaining_usd is not None:
        bounds["weekly"] = max(0, int(weekly_remaining_usd // max(reserve_per_agent_usd, 1e-9)))
    agents = max(0, min(bounds.values()))
    limited_by = min(bounds, key=lambda k: (bounds[k], list(bounds).index(k)))
    return TeamPlan(task_key, tuple(subtasks), comp, agents, budget, per, integration,
                    limited_by, len(subtasks) * len(ROLES))


# -- runners ----------------------------------------------------------------
@dataclass(frozen=True)
class Allocation:
    run: int
    queued: int
    runner: str


class GithubMatrixRunner:
    """Today's runner: one GitHub Actions matrix job per agent slot. GitHub
    caps concurrent jobs per account (20 on AJ's plan by default, a setting);
    demand beyond the cap waits in the queue for the next run."""
    name = "GitHub Actions"

    def __init__(self, max_jobs: int = DEFAULT_GHA_MAX_JOBS):
        if max_jobs < 1:
            raise ValueError("max_jobs must be at least 1")
        self.max_jobs = int(max_jobs)

    @classmethod
    def from_env(cls, env=os.environ) -> "GithubMatrixRunner":
        raw = (env.get(GHA_JOBS_ENV) or "").strip()
        return cls(int(raw) if raw.isdigit() and int(raw) > 0 else DEFAULT_GHA_MAX_JOBS)

    def allocate(self, demand: int, busy: int = 0) -> Allocation:
        free = max(0, self.max_jobs - max(0, busy))
        run = min(max(0, demand), free)
        return Allocation(run, max(0, demand) - run, self.name)

    def matrix(self, task_key: str, allocation: Allocation) -> list[dict]:
        return [{"task": task_key, "slot": i + 1} for i in range(allocation.run)]


class WorkerPoolRunner:
    """A pool of long-lived workers that each run ``worker_loop`` against the
    shared queue: tens to thousands, sized by the queue. Configured, not
    created: AJ provisions the workers (for example Render background
    workers) and sets ``LEDGERSLAB_WORKER_POOL`` and its maximum."""

    def __init__(self, platform: str, max_workers: int, scale_down_step: float = 0.5):
        if max_workers < 1:
            raise ValueError("max_workers must be at least 1")
        self.platform = platform
        self.name = f"worker pool ({platform})"
        self.max_workers = int(max_workers)
        self.scale_down_step = scale_down_step

    @classmethod
    def from_env(cls, env=os.environ) -> "WorkerPoolRunner | None":
        platform = (env.get(POOL_ENV) or "").strip().lower()
        raw = (env.get(POOL_MAX_ENV) or "").strip()
        if not platform or not raw.isdigit() or int(raw) < 1:
            return None
        return cls(platform, int(raw))

    def allocate(self, demand: int, busy: int = 0) -> Allocation:
        run = min(max(0, demand), self.max_workers)
        return Allocation(run, max(0, demand) - run, self.name)

    def desired_workers(self, current: int, ready: int, leased: int) -> int:
        """Grow at once to the work available; shrink by at most half a step at
        a time, and never below the workers holding leases."""
        target = min(self.max_workers, max(0, ready) + max(0, leased))
        if target >= current:
            return target
        floor = max(leased, math.floor(current * (1 - self.scale_down_step)))
        return max(target, floor)


def select_runner(env=os.environ):
    return WorkerPoolRunner.from_env(env) or GithubMatrixRunner.from_env(env)


# -- the queue --------------------------------------------------------------
@dataclass(frozen=True)
class SubClaim:
    task: str
    sid: str
    role: str
    fence: int
    agent: str
    vendor: str
    model: str
    expires: float
    reserve_usd: float


class Cancelled(Exception):
    """The task or the whole runtime was stopped."""


class ElasticQueue:
    """Sub-task leases in the runtime's own store, so one SQLite file (and
    ``BEGIN IMMEDIATE``) serialises every claim across threads and processes.
    """

    def __init__(self, store: Store, max_attempts: int = 3, lease_ttl: float | None = None):
        self.store = store
        self.max_attempts = max_attempts
        self.lease_ttl = lease_ttl if lease_ttl is not None else store.lease_ttl
        with store._lock:
            store.db.executescript(SCHEMA)

    # planning into the queue
    def enqueue(self, plan: TeamPlan) -> int:
        """Idempotent: a sub-task already queued is left as it is."""
        def fn(db):
            now = self.store.clock()
            added = 0
            for s in plan.subtasks:
                cur = db.execute(
                    "INSERT OR IGNORE INTO elastic_subtasks(task,sid,title,paths,depends_on,stage,"
                    "budget_usd,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (plan.task, s.sid, s.title, json.dumps(list(s.paths)),
                     json.dumps(list(s.depends_on)), BUILD, plan.per_subtask_usd, now, now))
                added += cur.rowcount
            self.store._audit(db, plan.task, "elastic", "enqueue", subtasks=len(plan.subtasks),
                              agents=plan.agents, limited_by=plan.limited_by)
            return added
        return self.store._tx(fn)

    def cancel(self, task: str, reason: str = "", actor: str = "human") -> None:
        """Stops every agent on the task: new claims are refused, results after
        this point are not recorded, open sub-tasks are marked cancelled."""
        self.store.stop("task:" + task, reason, actor)

        def fn(db):
            db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0,"
                       " updated_at=? WHERE task=? AND stage NOT IN (?,?)",
                       (CANCELLED, self.store.clock(), task, DONE, FAILED))
        self.store._tx(fn)

    def _stopped(self, db, task: str | None, agent: str, vendor: str) -> bool:
        scopes = ["global", "elastic", "peer:" + agent, "vendor:" + vendor]
        if task:
            scopes.append("task:" + task)
        q = "SELECT 1 FROM stops WHERE scope IN (%s) LIMIT 1" % ",".join("?" * len(scopes))
        return db.execute(q, scopes).fetchone() is not None

    @staticmethod
    def _committed(row) -> float:
        """Spent so far, with each unknown charge counted at its worst case: the
        whole allowance the agent was given for that claim."""
        return row["spent_usd"] + row["unknown_usd"]

    def claim(self, agent: str, vendor: str, model: str, *, task: str | None = None,
              reserve_usd: float = MIN_AGENT_RESERVE_USD,
              runner: str = "local runtime") -> SubClaim | None:
        def fn(db):
            if self._stopped(db, task, agent, vendor):
                return None
            now = self.store.clock()
            where, args = "stage IN (?,?,?,?)", list(ROLES)
            if task:
                where += " AND task=?"
                args.append(task)
            rows = db.execute(
                f"SELECT * FROM elastic_subtasks WHERE {where} AND (owner IS NULL OR lease_expires<=?)",
                (*args, now)).fetchall()
            if not rows:
                return None
            done = {(r[0], r[1]) for r in db.execute(
                "SELECT task, sid FROM elastic_subtasks WHERE stage=?", (DONE,))}
            stopped_tasks = {r[0][5:] for r in db.execute(
                "SELECT scope FROM stops WHERE scope LIKE 'task:%'")}
            touches: dict[tuple, list] = {}
            for t in db.execute("SELECT task, sid, role, vendor FROM elastic_touches"):
                touches.setdefault((t[0], t[1]), []).append((t[2], t[3]))
            eligible = []
            for r in rows:
                if r["task"] in stopped_tasks:
                    continue
                if not set(json.loads(r["depends_on"])) <= {s for t, s in done if t == r["task"]}:
                    continue
                if r["budget_usd"] - self._committed(r) < reserve_usd:
                    continue
                past = touches.get((r["task"], r["sid"]), [])
                builders = {v for role, v in past if role == BUILD}
                checkers = {v for role, v in past if role in CHECK_ROLES}
                if r["stage"] == BUILD and vendor in checkers:
                    continue
                if r["stage"] in CHECK_ROLES and (vendor in builders or vendor in checkers):
                    continue
                eligible.append(r)
            if not eligible:
                return None
            row = max(eligible, key=lambda r: (PRIORITY[r["stage"]], -r["created_at"],
                                               -int(r["sid"][1:]) if r["sid"][1:].isdigit() else 0))
            expired = row["owner"] is not None
            attempts = row["attempts"] + (1 if expired else 0)
            if attempts >= self.max_attempts:
                db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0,"
                           " attempts=?, updated_at=? WHERE task=? AND sid=?",
                           (FAILED, attempts, now, row["task"], row["sid"]))
                self.store._audit(db, row["task"], "elastic", "subtask_failed", sid=row["sid"],
                                  reason="lease expired too often")
                return None
            fence = row["fence"] + 1
            expires = now + self.lease_ttl
            db.execute("UPDATE elastic_subtasks SET owner=?, vendor=?, lease_expires=?, fence=?,"
                       " attempts=?, updated_at=? WHERE task=? AND sid=?",
                       (agent, vendor, expires, fence, attempts, now, row["task"], row["sid"]))
            if expired:
                # The lost agent may have spent its whole allowance: count it as
                # unknown at that worst case, never as zero.
                lost = db.execute("SELECT COALESCE(SUM(reserve_usd),0), COUNT(*) FROM elastic_agents"
                                  " WHERE task=? AND sid=? AND finished_at IS NULL",
                                  (row["task"], row["sid"])).fetchone()
                db.execute("UPDATE elastic_subtasks SET unknown_calls=unknown_calls+?,"
                           " unknown_usd=unknown_usd+? WHERE task=? AND sid=?",
                           (lost[1], lost[0], row["task"], row["sid"]))
                db.execute("UPDATE elastic_agents SET finished_at=?, outcome='lost', spend_known=0,"
                           " spent_usd=NULL WHERE task=? AND sid=? AND finished_at IS NULL",
                           (now, row["task"], row["sid"]))
                db.execute("UPDATE worker_runs SET finished_at=?, outcome='lost' WHERE task=?"
                           " AND finished_at IS NULL AND agent_id=?",
                           (now, f"{row['task']}#{row['sid']}", row["owner"]))
            run_id = db.execute(
                "INSERT INTO worker_runs (task,agent_id,function,provider,vendor,model,runner,"
                "started_at,heartbeat_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"{row['task']}#{row['sid']}", agent, TOWER_FUNCTION[row["stage"]],
                 model.split("/", 1)[0] if "/" in model else vendor, vendor, model, runner,
                 now, now)).lastrowid
            db.execute("INSERT INTO elastic_agents(agent_id,task,sid,role,vendor,model,runner,"
                       "fence,worker_run_id,reserve_usd,started_at,heartbeat_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (agent, row["task"], row["sid"], row["stage"], vendor, model, runner,
                        fence, run_id, reserve_usd, now, now))
            self.store._audit(db, row["task"], agent, "elastic_claim", sid=row["sid"],
                              role=row["stage"], fence=fence, vendor=vendor, model=model)
            return SubClaim(row["task"], row["sid"], row["stage"], fence, agent, vendor, model,
                            expires, reserve_usd)
        return self.store._tx(fn)

    def _row(self, db, claim: SubClaim):
        return db.execute("SELECT * FROM elastic_subtasks WHERE task=? AND sid=?",
                          (claim.task, claim.sid)).fetchone()

    def _check(self, db, claim: SubClaim):
        row = self._row(db, claim)
        if (row is None or row["owner"] != claim.agent or row["fence"] != claim.fence
                or row["lease_expires"] <= self.store.clock()):
            raise StaleLease(f"{claim.task}#{claim.sid}")
        return row

    def heartbeat(self, claim: SubClaim) -> SubClaim:
        def fn(db):
            if self._stopped(db, claim.task, claim.agent, claim.vendor):
                raise Cancelled(f"{claim.task}#{claim.sid}")
            self._check(db, claim)
            now = self.store.clock()
            expires = now + self.lease_ttl
            db.execute("UPDATE elastic_subtasks SET lease_expires=? WHERE task=? AND sid=?",
                       (expires, claim.task, claim.sid))
            db.execute("UPDATE elastic_agents SET heartbeat_at=? WHERE task=? AND sid=? AND fence=?",
                       (now, claim.task, claim.sid, claim.fence))
            db.execute("UPDATE worker_runs SET heartbeat_at=? WHERE id=(SELECT worker_run_id"
                       " FROM elastic_agents WHERE task=? AND sid=? AND fence=?)",
                       (now, claim.task, claim.sid, claim.fence))
            return SubClaim(claim.task, claim.sid, claim.role, claim.fence, claim.agent,
                            claim.vendor, claim.model, expires, claim.reserve_usd)
        return self.store._tx(fn)

    def complete(self, claim: SubClaim, outcome: str, *, spent_usd: float | None,
                 branch: str | None = None, head_sha: str | None = None,
                 summary: str = "") -> str:
        """Record a result under the lease. Idempotent: the same result for the
        same lease, sent twice, is recorded once. ``spent_usd`` None means the
        charge is unknown: it stays counted at its worst case."""
        if outcome not in (PASS, REJECT, ERROR):
            raise ValueError(outcome)
        if spent_usd is not None and (not math.isfinite(spent_usd) or spent_usd < 0):
            raise ValueError("spent_usd must be a known non-negative amount or None")

        def fn(db):
            row = self._row(db, claim)
            if row is None:
                raise StaleLease(f"{claim.task}#{claim.sid}")
            if row["last_fence"] == claim.fence:
                return row["stage"]  # already recorded
            # After a stop or a cancel the result is not acted on, but what the
            # agent spent and who touched the sub-task are still recorded.
            stopped = (self._stopped(db, claim.task, claim.agent, claim.vendor)
                       or row["stage"] == CANCELLED)
            if not stopped:
                row = self._check(db, claim)
            elif row["fence"] != claim.fence or row["owner"] not in (claim.agent, None):
                raise StaleLease(f"{claim.task}#{claim.sid}")
            now = self.store.clock()
            spent = row["spent_usd"] + (spent_usd or 0.0)
            unknown = row["unknown_calls"] + (1 if spent_usd is None else 0)
            unknown_usd = row["unknown_usd"] + (claim.reserve_usd if spent_usd is None else 0.0)
            db.execute("INSERT INTO elastic_touches(task,sid,role,vendor,agent,ts) VALUES (?,?,?,?,?,?)",
                       (claim.task, claim.sid, claim.role, claim.vendor, claim.agent, now))
            attempts = row["attempts"]
            if stopped:
                stage = CANCELLED
            elif outcome == PASS:
                stage = NEXT[claim.role]
            elif outcome == REJECT and claim.role in CHECK_ROLES:
                attempts += 1
                stage = BUILD if attempts < self.max_attempts else FAILED
            else:
                attempts += 1
                stage = claim.role if attempts < self.max_attempts else FAILED
            db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0,"
                       " attempts=?, spent_usd=?, unknown_calls=?, unknown_usd=?, branch=COALESCE(?,branch),"
                       " head_sha=COALESCE(?,head_sha), last_fence=?, last_result=?, updated_at=?"
                       " WHERE task=? AND sid=?",
                       (stage, attempts, spent, unknown, unknown_usd, branch, head_sha, claim.fence,
                        json.dumps({"role": claim.role, "outcome": outcome,
                                    "summary": summary[:500]}), now, claim.task, claim.sid))
            db.execute("UPDATE elastic_agents SET finished_at=?, outcome=?, spent_usd=?,"
                       " spend_known=?, heartbeat_at=? WHERE task=? AND sid=? AND fence=?",
                       (now, outcome, spent_usd, 0 if spent_usd is None else 1, now,
                        claim.task, claim.sid, claim.fence))
            db.execute("UPDATE worker_runs SET finished_at=?, outcome=?, heartbeat_at=? WHERE"
                       " id=(SELECT worker_run_id FROM elastic_agents WHERE task=? AND sid=?"
                       " AND fence=?)", (now, outcome, now, claim.task, claim.sid, claim.fence))
            self.store._audit(db, claim.task, claim.agent, "elastic_complete", sid=claim.sid,
                              role=claim.role, outcome=outcome, stage=stage,
                              usd=spent_usd, vendor=claim.vendor)
            return stage
        return self.store._tx(fn)

    def requeue_conflict(self, task: str, sid: str, reason: str) -> None:
        """Merge-back found a conflict: rebuild this sub-task on top of the
        combined branch. Its review history stays, so independence holds."""
        def fn(db):
            db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0,"
                       " last_fence=NULL, updated_at=? WHERE task=? AND sid=? AND stage=?",
                       (BUILD, self.store.clock(), task, sid, DONE))
            self.store._audit(db, task, "elastic", "requeue_conflict", sid=sid, reason=reason[:200])
        self.store._tx(fn)

    # reading
    def subtasks(self, task: str) -> list[dict]:
        with self.store._lock:
            return [dict(r) for r in self.store.db.execute(
                "SELECT * FROM elastic_subtasks WHERE task=? ORDER BY created_at, sid", (task,))]

    def finished(self, task: str) -> bool:
        rows = self.subtasks(task)
        return bool(rows) and all(r["stage"] in (DONE, FAILED, CANCELLED) for r in rows)

    def counts(self, task: str | None = None) -> dict:
        now = self.store.clock()
        q = "SELECT stage, owner, lease_expires FROM elastic_subtasks" + (" WHERE task=?" if task else "")
        with self.store._lock:
            rows = self.store.db.execute(q, (task,) if task else ()).fetchall()
        leased = sum(1 for r in rows if r["owner"] and r["lease_expires"] > now)
        open_ = sum(1 for r in rows if r["stage"] in ROLES)
        return {"open": open_, "leased": leased, "ready": open_ - leased,
                "done": sum(1 for r in rows if r["stage"] == DONE),
                "failed": sum(1 for r in rows if r["stage"] == FAILED),
                "cancelled": sum(1 for r in rows if r["stage"] == CANCELLED)}


# -- the worker -------------------------------------------------------------
AgentFn = Callable[[SubClaim, Callable[[], SubClaim]], dict]


def worker_loop(queue: ElasticQueue, agent_fn: AgentFn, *, agent: str, vendor: str, model: str,
                task: str | None = None, runner: str = "local runtime",
                reserve_usd: float = MIN_AGENT_RESERVE_USD, max_claims: int | None = None,
                idle_exit: bool = True, sleep: Callable[[float], None] = time.sleep,
                poll_seconds: float = 5.0) -> dict:
    """One worker: claim, work (calling ``beat`` to keep the lease), record,
    repeat. ``agent_fn`` returns ``{"outcome", "spent_usd", "branch",
    "head_sha", "summary"}``; an exception counts as an error with an unknown
    charge. Stops on the stop switches, on an empty queue (``idle_exit``) or
    after ``max_claims``."""
    stats = {"claims": 0, "passed": 0, "rejected": 0, "errors": 0, "stale": 0, "cancelled": 0}
    while max_claims is None or stats["claims"] < max_claims:
        claim = queue.claim(agent, vendor, model, task=task, reserve_usd=reserve_usd, runner=runner)
        if claim is None:
            if idle_exit or queue.store.stopped("elastic"):
                break
            sleep(poll_seconds)
            continue
        stats["claims"] += 1
        holder = {"claim": claim}

        def beat():
            holder["claim"] = queue.heartbeat(holder["claim"])
            return holder["claim"]
        try:
            result = agent_fn(claim, beat) or {}
            outcome = result.get("outcome", ERROR)
            spent = result.get("spent_usd")
        except Cancelled:
            stats["cancelled"] += 1
            continue
        except StaleLease:
            stats["stale"] += 1
            continue
        except Exception as exc:  # the agent failed; its charge is unknown
            result, outcome, spent = {"summary": f"{type(exc).__name__}"}, ERROR, None
        try:
            queue.complete(holder["claim"], outcome, spent_usd=spent, branch=result.get("branch"),
                           head_sha=result.get("head_sha"), summary=result.get("summary", ""))
        except StaleLease:
            stats["stale"] += 1
            continue
        stats[{PASS: "passed", REJECT: "rejected"}.get(outcome, "errors")] += 1
    return stats


# -- merge-back -------------------------------------------------------------
@dataclass
class Integration:
    branch: str
    merged: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)
    missing: list = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.conflicts and not self.missing


def merge_order(rows: list[dict]) -> list[dict]:
    """Done sub-tasks in dependency order (stable by sub-task number)."""
    done = [r for r in rows if r["stage"] == DONE]
    by = {r["sid"]: r for r in done}
    seen, out = set(), []

    def visit(r, path=()):
        if r["sid"] in seen:
            return
        if r["sid"] in path:
            raise ValueError("dependency cycle")
        for d in json.loads(r["depends_on"]):
            if d in by:
                visit(by[d], path + (r["sid"],))
        seen.add(r["sid"])
        out.append(r)
    for r in sorted(done, key=lambda r: int(r["sid"][1:]) if r["sid"][1:].isdigit() else 0):
        visit(r)
    return out


_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")


def integrate(repo_dir: str, base: str, into: str, rows: list[dict],
              git: Callable[..., subprocess.CompletedProcess] | None = None) -> Integration:
    """Merge every done sub-task's branch, in dependency order, into one new
    branch ``into`` made from ``base``. A conflicting merge is aborted and that
    sub-task is reported, so the caller can rebuild it on top. Nothing is
    pushed: the caller pushes ``into`` and opens the single PR."""
    for name in (base, into):
        if not _BRANCH.fullmatch(name) or name.startswith("-"):
            raise ValueError(f"unsafe branch name: {name!r}")

    def run(*args, check=True):
        if git:
            return git(*args, check=check)
        return subprocess.run(["git", "-C", repo_dir, *args], check=check,
                              capture_output=True, text=True)
    out = Integration(into)
    run("checkout", "-q", "-B", into, base)
    for r in merge_order(rows):
        br = r.get("branch")
        if not br or not _BRANCH.fullmatch(br) or br.startswith("-"):
            out.missing.append(r["sid"])
            continue
        res = run("merge", "--no-ff", "-q", "-m", f"elastic: merge {r['sid']} ({br})", br, check=False)
        if res.returncode == 0:
            out.merged.append(r["sid"])
        else:
            run("merge", "--abort", check=False)
            out.conflicts.append(r["sid"])
    return out


def merge_back(queue: ElasticQueue, task: str, repo_dir: str, base: str, into: str,
               git=None) -> Integration | None:
    """When every sub-task of ``task`` is done: combine them into ``into``.
    Conflicting sub-tasks go back to be rebuilt on top, and the task is not
    ready until a later merge-back is clean. Returns None while sub-tasks are
    still open or the task was cancelled or failed (a person decides then)."""
    rows = queue.subtasks(task)
    if not rows or any(r["stage"] != DONE for r in rows):
        return None
    out = integrate(repo_dir, base, into, rows, git=git)
    for sid in out.conflicts + out.missing:
        queue.requeue_conflict(task, sid, "merge-back: " + ("conflict" if sid in out.conflicts
                                                            else "no branch recorded"))
    queue.store._tx(lambda db: queue.store._audit(
        db, task, "elastic", "merge_back", branch=into, merged=out.merged,
        conflicts=out.conflicts, missing=out.missing, clean=out.clean))
    return out


# -- what the Control Tower shows ------------------------------------------
def snapshot(queue: ElasticQueue, task: str | None = None, heartbeat_ttl: float = 90.0) -> dict:
    now = queue.store.clock()
    q = "SELECT * FROM elastic_agents" + (" WHERE task=?" if task else "") + " ORDER BY started_at"
    with queue.store._lock:
        rows = [dict(r) for r in queue.store.db.execute(q, (task,) if task else ())]
    agents = []
    for r in rows:
        if r["finished_at"] is not None:
            status = "finished"
        elif now - r["heartbeat_at"] <= heartbeat_ttl:
            status = "live"
        else:
            status = "stale"
        agents.append({"agent": r["agent_id"], "task": r["task"], "subtask": r["sid"],
                       "role": r["role"], "vendor": r["vendor"], "model": r["model"],
                       "runner": r["runner"], "status": status,
                       "heartbeat_age_s": round(now - r["heartbeat_at"], 1),
                       # unknown is shown as unknown, never as zero
                       "spent_usd": r["spent_usd"] if r["spend_known"] else None,
                       "outcome": r["outcome"]})
    known = [a["spent_usd"] for a in agents if a["spent_usd"] is not None]
    return {"agents": agents,
            "live": sum(1 for a in agents if a["status"] == "live"),
            "stale": sum(1 for a in agents if a["status"] == "stale"),
            "spent_known_usd": round(sum(known), 4),
            "unknown_charges": sum(1 for a in agents
                                   if a["status"] == "finished" and a["spent_usd"] is None),
            "subtasks": queue.counts(task)}


# -- simulation and command line -------------------------------------------
SIM_VENDORS = ("openai", "anthropic", "x-ai", "deepseek")


def simulate(workers: int, subtasks: int, *, store: Store | None = None,
             vendors: tuple = SIM_VENDORS, fail_every: int = 0, seed_task: str = "sim#1",
             budget_line: str | None = None) -> dict:
    """Zero paid calls: ``workers`` fake agents (vendors in rotation) drain one
    task of ``subtasks`` independent items, interleaved step by step. Returns
    peak concurrency, outcomes and spend. Used by the tests and by
    ``python -m runtime elastic simulate``."""
    store = store or Store(":memory:", clock=_SimClock())
    queue = ElasticQueue(store)
    body = "\n".join(f"- item {i} in `pkg/m{i}.py`" for i in range(1, subtasks + 1))
    if budget_line:
        body = budget_line + "\n" + body
    plan = size_team({"title": "simulated", "body": body}, task_key=seed_task,
                     slots=workers, weekly_remaining_usd=None, reserve_per_agent_usd=0.05)
    queue.enqueue(plan)
    agents = [(f"sim-{i + 1}", vendors[i % len(vendors)]) for i in range(workers)]
    peak = steps = 0
    calls = 0
    while not queue.finished(seed_task) and steps < 10_000:
        steps += 1
        held = []
        for agent, vendor in agents:
            c = queue.claim(agent, vendor, f"{vendor}/sim", task=seed_task, reserve_usd=0.05)
            if c:
                held.append(c)
        if not held:
            break
        peak = max(peak, len(held))
        for c in held:
            calls += 1
            bad = fail_every and calls % fail_every == 0
            queue.complete(c, ERROR if bad else PASS, spent_usd=None if bad else 0.01,
                           branch=f"elastic/{seed_task.replace('#', '-')}/{c.sid}")
        store.clock.advance(1)
    counts = queue.counts(seed_task)
    snap = snapshot(queue, seed_task)
    return {"workers": workers, "subtasks": subtasks, "planned_agents": plan.agents,
            "limited_by": plan.limited_by, "peak_concurrent": peak, "steps": steps,
            "counts": counts, "spent_known_usd": snap["spent_known_usd"],
            "unknown_charges": snap["unknown_charges"]}


class _SimClock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def cli(args) -> int:
    """``python -m runtime elastic plan|status|simulate``. Read-only or local:
    nothing here calls a model, writes to GitHub or starts a service."""
    if args.elastic_cmd == "simulate":
        out = simulate(args.workers, args.subtasks)
    elif args.elastic_cmd == "plan":
        with open(args.issue_json, encoding="utf-8") as f:
            issue = json.load(f)
        runner = select_runner()
        slots = getattr(runner, "max_jobs", None) or getattr(runner, "max_workers")
        p = size_team(issue, task_key=args.task or f"issue#{issue.get('number', '?')}",
                      slots=slots, weekly_remaining_usd=args.weekly_remaining)
        out = {"task": p.task, "runner": runner.name, "agents_at_once": p.agents,
               "limited_by": p.limited_by, "complexity": p.complexity,
               "budget_usd": p.budget_usd, "per_subtask_usd": p.per_subtask_usd,
               "integration_usd": p.integration_usd, "roles_total": p.roles_total,
               "subtasks": [{"sid": s.sid, "title": s.title, "paths": list(s.paths),
                             "depends_on": list(s.depends_on)} for s in p.subtasks]}
    else:
        out = snapshot(ElasticQueue(Store(args.state)), args.task)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0
