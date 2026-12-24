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

import hashlib
import json
import math
import os
import posixpath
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
BLOCKED = "blocked"        # no eligible independent vendor left: a person decides
_SHA = re.compile(r"[0-9a-f]{40}")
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
_PATH = re.compile(r"`?((?:[\w.-]+/)*[\w-]+\.(?:py|js|ts|tsx|jsx|md|yml|yaml|json|toml|css|html|sql|sh"
                   r"|txt|cfg|ini|lock|rst|csv|svg|xml|env|j2|mjs|cjs))`?")
# An explicit path reference in backticks is a path whatever its name
# (``Dockerfile``, ``a.tar.gz``, ``.github/x``): R2-F9.
_QUOTED = re.compile(r"`([\w./-]+)`")
_BARE_FILES = frozenset({"Dockerfile", "Makefile", "Procfile", "LICENSE", "Gemfile", "Rakefile",
                         "Jenkinsfile", "Vagrantfile", "CODEOWNERS", "NOTICE"})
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
  rebuild_base TEXT, conflicts INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY (task, sid)
);
CREATE TABLE IF NOT EXISTS elastic_tasks (
  task TEXT PRIMARY KEY, max_agents INTEGER NOT NULL, budget_cents INTEGER NOT NULL,
  plan_digest TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS elastic_touches (
  task TEXT NOT NULL, sid TEXT NOT NULL, role TEXT NOT NULL, vendor TEXT NOT NULL,
  model TEXT NOT NULL, agent TEXT NOT NULL, ts REAL NOT NULL, fence INTEGER
);
CREATE INDEX IF NOT EXISTS elastic_touches_sub ON elastic_touches(task, sid);
CREATE TABLE IF NOT EXISTS elastic_agents (
  agent_id TEXT NOT NULL, task TEXT NOT NULL, sid TEXT NOT NULL, role TEXT NOT NULL,
  vendor TEXT NOT NULL, model TEXT NOT NULL, runner TEXT NOT NULL, fence INTEGER NOT NULL,
  worker_run_id INTEGER, reserve_usd REAL NOT NULL CHECK (reserve_usd > 0), started_at REAL NOT NULL, heartbeat_at REAL NOT NULL,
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
    shares_usd: tuple = ()      # each sub-task's own budget, in sub-task order; sums exactly


def _norm(path: str) -> str | None:
    """A repository-relative path, normalised so aliases compare equal
    (``./src/a.py`` is ``src/a.py``). Paths leaving the repository are dropped."""
    p = posixpath.normpath(path.strip().strip("`").replace("\\", "/"))
    if p in ("", ".") or p.startswith("/") or p == ".." or p.startswith("../"):
        return None
    return p


def _paths(text: str) -> tuple:
    found = list(_PATH.findall(text))
    found += [m for m in _QUOTED.findall(text)
              if "/" in m or "." in m.strip(".") or m in _BARE_FILES]
    return tuple(sorted({q for q in (_norm(m) for m in found) if q}))


def decompose(issue: dict) -> list[SubTask]:
    """Deterministic: each listed item in the issue becomes a sub-task. An item
    naming a file an earlier item names waits for it; "after item N" adds an
    explicit dependency on any other item, earlier or later. A reference to an
    item that does not exist, or a cycle, is refused (ValueError): a plan that
    cannot be ordered never reaches the queue. No items: one sub-task."""
    body = issue.get("body") or ""
    raw = [m.group(1).strip() for m in _ITEM.finditer(body)]
    items = [i for i in raw if len(i) >= 3]
    if len(items) > MAX_SUBTASKS:
        raise ValueError(f"more than {MAX_SUBTASKS} items: split the task")
    if not items:
        title = (issue.get("title") or "task").strip()[:200]
        return [SubTask("s1", title, _paths(body))]
    out: list[SubTask] = []
    last_owner: dict[str, str] = {}
    for n, text in enumerate(items, start=1):
        sid = f"s{n}"
        paths = _paths(text)
        deps = {last_owner[p] for p in paths if p in last_owner}
        for ref in _AFTER.findall(text):
            k = int(ref)
            if not 1 <= k <= len(items) or k == n:
                raise ValueError(f"item {n} refers to item {k}, which it cannot depend on")
            deps.add(f"s{k}")
        for p in paths:
            last_owner[p] = sid
        out.append(SubTask(sid, text[:200], paths, tuple(sorted(deps, key=lambda s: int(s[1:])))))
    _topo(out)                      # raises on a cycle
    return out


def _topo(subtasks: list) -> list:
    """Dependency order (stable by number); ValueError on a cycle or an unknown id."""
    by = {s.sid: s for s in subtasks}
    seen, path, out = set(), set(), []

    def visit(s):
        if s.sid in seen:
            return
        if s.sid in path:
            raise ValueError("dependency cycle")
        path.add(s.sid)
        for d in s.depends_on:
            if d not in by:
                raise ValueError(f"unknown dependency {d}")
            visit(by[d])
        path.discard(s.sid)
        seen.add(s.sid)
        out.append(s)
    for s in subtasks:
        visit(s)
    return out


def width(subtasks: Iterable[SubTask]) -> int:
    """The most sub-tasks that can be in progress at once: the largest set of
    mutually independent sub-tasks (an antichain of the dependency order). By
    Dilworth's theorem that is n minus a maximum matching in the bipartite
    graph of the transitive "must come before" relation. Exact, n <= 64."""
    subs = _topo(list(subtasks))
    if not subs:
        return 1
    idx = {s.sid: i for i, s in enumerate(subs)}
    n = len(subs)
    before = [set() for _ in range(n)]          # before[j]: every i that must precede j
    for j, s in enumerate(subs):
        for d in s.depends_on:
            i = idx[d]
            before[j] |= {i} | before[i]
    after = [[j for j in range(n) if i in before[j]] for i in range(n)]
    match_to = [-1] * n

    def augment(i, seen):
        for j in after[i]:
            if j in seen:
                continue
            seen.add(j)
            if match_to[j] < 0 or augment(match_to[j], seen):
                match_to[j] = i
                return True
        return False
    matching = sum(1 for i in range(n) if augment(i, set()))
    return max(1, n - matching)


def complexity(issue: dict, subtasks: list[SubTask]) -> dict:
    paths = {p for s in subtasks for p in s.paths}
    return {"size": task_size(issue), "subtasks": len(subtasks), "files": len(paths),
            "parallel_width": width(subtasks),
            "chain": max(1, len(subtasks) - width(subtasks) + 1) if subtasks else 1}


def split_cents(budget_usd: float, n: int) -> tuple[int, list[int]]:
    """The task budget in whole cents: a quarter kept for the combined PR
    (rounded down), the rest split across ``n`` sub-tasks with no rounding up:
    the parts always add up to the budget exactly."""
    total = int(math.floor(round(budget_usd * 100, 6)))
    integration = int(math.floor(total * INTEGRATION_SHARE))
    rest = total - integration
    n = max(1, n)
    shares = [rest // n + (1 if i < rest % n else 0) for i in range(n)]
    return integration, shares


def size_team(issue: dict, *, task_key: str, slots: int, weekly_remaining_usd: float | None,
              reserve_per_agent_usd: float = MIN_AGENT_RESERVE_USD,
              subtasks: list[SubTask] | None = None, ceiling_usd: float | None = None) -> TeamPlan:
    """How many agents work at once. Complexity sets the demand; the runner's
    slots, the task's own budget and the weekly remainder bound it. The task
    budget is the one ``workforce.task_budget`` already gives: it is split
    across sub-tasks in whole cents, never raised and never rounded up. Only
    sub-tasks whose own share can fund one agent's allowance count towards the
    budget bound: pooled money does not make an unaffordable sub-task runnable.

    ``ceiling_usd`` is the administrator's per-task limit. It covers the whole
    task, all sub-tasks and agents together, so a lower ceiling lowers the
    budget that is split."""
    subtasks = subtasks if subtasks is not None else decompose(issue)
    comp = complexity(issue, subtasks)
    budget = task_budget(issue)
    if ceiling_usd is not None:
        budget = min(budget, allowance(ceiling_usd))
    integration_c, shares = split_cents(budget, len(subtasks))
    reserve_c = int(math.ceil(round(max(reserve_per_agent_usd, 0.0) * 100, 6)))
    affordable = sum(1 for c in shares if c >= max(1, reserve_c))
    demand = comp["parallel_width"]
    bounds = {"complexity": demand, "runner": max(0, int(slots)), "budget": affordable}
    if weekly_remaining_usd is not None:
        bounds["weekly"] = max(0, int((weekly_remaining_usd * 100 + 1e-6) // max(1, reserve_c)))
    agents = max(0, min(bounds.values()))
    limited_by = min(bounds, key=lambda k: (bounds[k], list(bounds).index(k)))
    per = min(shares) / 100 if shares else 0.0
    return TeamPlan(task_key, tuple(subtasks), comp, agents, budget, per, integration_c / 100,
                    limited_by, len(subtasks) * len(ROLES), tuple(c / 100 for c in shares))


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


class AllowanceExceeded(Exception):
    """A paid call was refused before it was made: it would pass the lease's
    allowance, or the shared budget gate said no (R2-F1)."""


class IdentityMismatch(ValueError):
    """The vendor an agent claims to be is not the vendor of its model."""


# Other spellings of one company. Independence is between companies, so each
# company has exactly one name here: the prefix its models carry on OpenRouter.
VENDOR_ALIASES = {"xai": "x-ai", "grok": "x-ai", "mistral": "mistralai", "moonshot": "moonshotai",
                  "kimi": "moonshotai", "gemini": "google", "claude": "anthropic"}
_MODEL = re.compile(r"([a-z0-9][a-z0-9._-]*)/([a-z0-9][a-z0-9._-]*)")


def canonical_vendor(vendor: str) -> str:
    v = str(vendor or "").strip().lower()
    return VENDOR_ALIASES.get(v, v)


def canonical_model(model: str) -> str:
    """``vendor/name`` with the company's one name; a variant such as ``:free``
    is the same model. A model that does not name its vendor is refused."""
    m = _MODEL.fullmatch(str(model or "").strip().lower().split(":", 1)[0])
    if m is None:
        raise IdentityMismatch(f"model must be written vendor/name: {model!r}")
    return f"{canonical_vendor(m[1])}/{m[2]}"


def identity(vendor: str, model: str) -> tuple[str, str]:
    """The one (vendor, model) an agent counts as. The model decides the vendor;
    an agent that names a different vendor is refused, never believed."""
    full = canonical_model(model)
    owner = full.split("/", 1)[0]
    if canonical_vendor(vendor) != owner:
        raise IdentityMismatch(f"{model!r} is not a model of vendor {vendor!r}")
    return owner, full


def allowance(usd) -> float:
    """A lease's allowance: a finite amount above zero, or ValueError."""
    if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or usd <= 0:
        raise ValueError("a lease's allowance must be a finite amount above zero")
    return float(usd)


def plan_digest(plan: TeamPlan) -> str:
    body = json.dumps({"subtasks": [[x.sid, x.title, list(x.paths), list(x.depends_on)] for x in plan.subtasks],
                       "shares": [round(c * 100) for c in plan.shares_usd], "agents": plan.agents,
                       "budget": round(plan.budget_usd * 100)}, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


class ElasticQueue:
    """Sub-task leases in the runtime's own store, so one SQLite file (and
    ``BEGIN IMMEDIATE``) serialises every claim across threads and processes.

    ``vendors`` is the configured set of companies. When given, a sub-task
    whose next role has no eligible independent vendor left moves to
    ``blocked`` (a person decides) instead of waiting for ever.
    ``models`` is the configured set of models (``vendor/name``). When given,
    only those may claim, and ``vendors`` follows from it.
    """

    def __init__(self, store: Store, max_attempts: int = 3, lease_ttl: float | None = None,
                 vendors: Iterable[str] | None = None, models: Iterable[str] | None = None):
        self.store = store
        self.max_attempts = max_attempts
        self.lease_ttl = lease_ttl if lease_ttl is not None else store.lease_ttl
        self.configure(models, vendors)
        with store._lock:
            store.db.executescript(SCHEMA)

    def configure(self, models: Iterable[str] | None, vendors: Iterable[str] | None = None) -> None:
        """Say which models may claim from now on (and so which vendors)."""
        self.models = frozenset(canonical_model(m) for m in models) if models is not None else None
        if vendors is None and self.models is not None:
            vendors = sorted({m.split("/", 1)[0] for m in self.models})
        self.vendors = tuple(dict.fromkeys(canonical_vendor(v) for v in vendors)) if vendors else None

    # planning into the queue
    def enqueue(self, plan: TeamPlan) -> int:
        """Idempotent only for the identical plan: the same plan again adds
        nothing; a changed plan for a task already queued is refused
        (ValueError), so allocations, spend and dependencies from two plans
        never mix. The plan's agent limit is stored and enforced at claim."""
        digest = plan_digest(plan)
        shares = plan.shares_usd or tuple([plan.per_subtask_usd] * len(plan.subtasks))

        def fn(db):
            now = self.store.clock()
            have = db.execute("SELECT plan_digest FROM elastic_tasks WHERE task=?", (plan.task,)).fetchone()
            if have is not None:
                if have[0] != digest:
                    raise ValueError(f"{plan.task}: a different plan is already queued; replan is not supported")
                return 0
            db.execute("INSERT INTO elastic_tasks(task,max_agents,budget_cents,plan_digest,created_at)"
                       " VALUES (?,?,?,?,?)", (plan.task, int(plan.agents), round(plan.budget_usd * 100),
                                              digest, now))
            for s_, share in zip(plan.subtasks, shares):
                db.execute(
                    "INSERT INTO elastic_subtasks(task,sid,title,paths,depends_on,stage,"
                    "budget_usd,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (plan.task, s_.sid, s_.title, json.dumps(list(s_.paths)),
                     json.dumps(list(s_.depends_on)), BUILD, share, now, now))
            self.store._audit(db, plan.task, "elastic", "enqueue", subtasks=len(plan.subtasks),
                              agents=plan.agents, limited_by=plan.limited_by)
            return len(plan.subtasks)
        return self.store._tx(fn)

    def cancel(self, task: str, reason: str = "", actor: str = "human") -> None:
        """Stops every agent on the task: new claims are refused, results after
        this point are not recorded, open sub-tasks are marked cancelled."""
        self.store.stop("task:" + task, reason, actor)

        def fn(db):
            now = self.store.clock()
            # R2-F3: every open lease is settled here, in the same transaction,
            # at its worst case (the whole allowance, as unknown). A worker
            # that later reports finds its run closed and changes nothing; one
            # that never reports leaves nothing open.
            for a in db.execute("SELECT sid, fence, reserve_usd FROM elastic_agents WHERE task=?"
                                " AND finished_at IS NULL", (task,)).fetchall():
                self._finish_runs(db, task, a["sid"], a["fence"], now, "cancelled", None)
                db.execute("UPDATE elastic_subtasks SET unknown_calls=unknown_calls+1,"
                           " unknown_usd=unknown_usd+? WHERE task=? AND sid=?",
                           (a["reserve_usd"], task, a["sid"]))
            db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0,"
                       " updated_at=? WHERE task=? AND stage NOT IN (?,?)",
                       (CANCELLED, now, task, DONE, FAILED))
        self.store._tx(fn)

    def _stopped(self, db, task: str | None, agent: str, vendor: str) -> bool:
        scopes = ["global", "elastic", "peer:" + agent, "vendor:" + vendor]
        scopes += ["vendor:" + a for a, v in VENDOR_ALIASES.items() if v == vendor]
        if task:
            scopes.append("task:" + task)
        q = "SELECT 1 FROM stops WHERE scope IN (%s) LIMIT 1" % ",".join("?" * len(scopes))
        return db.execute(q, scopes).fetchone() is not None

    @staticmethod
    def _committed(row) -> float:
        """Spent so far, with each unknown charge counted at its worst case: the
        whole allowance the agent was given for that claim."""
        return row["spent_usd"] + row["unknown_usd"]

    @staticmethod
    def _touched(db, task, sid):
        """Who built and who checked: vendors and models together (a model
        contains a ``/``, a vendor never does)."""
        past = db.execute("SELECT role, vendor, model FROM elastic_touches WHERE task=? AND sid=?",
                          (task, sid)).fetchall()
        return ({x for r, v, m in past if r == BUILD for x in (v, m)},
                {x for r, v, m in past if r in CHECK_ROLES for x in (v, m)})

    @staticmethod
    def _allowed(stage, who, builders, checkers) -> bool:
        """``who`` is the agent's vendor and, at a claim, its model."""
        who = set(who)
        return not who & checkers and (stage == BUILD or not who & builders)

    def _block_if_stuck(self, db, task, sid, stage, now) -> str:
        """Move a sub-task to ``blocked`` when no configured vendor may take its
        next role (independence would otherwise be broken, or it would wait for ever)."""
        if self.vendors is None or stage not in ROLES:
            return stage
        builders, checkers = self._touched(db, task, sid)
        if any(self._allowed(stage, (v,), builders, checkers) for v in self.vendors):
            return stage
        db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0, updated_at=?"
                   " WHERE task=? AND sid=?", (BLOCKED, now, task, sid))
        self.store._audit(db, task, "elastic", "subtask_blocked", sid=sid, role=stage,
                          reason="no independent vendor left")
        return BLOCKED

    def _finish_runs(self, db, task, sid, fence, now, outcome, spent):
        db.execute("UPDATE elastic_agents SET finished_at=?, outcome=?, spent_usd=?, spend_known=?,"
                   " heartbeat_at=? WHERE task=? AND sid=? AND fence=? AND finished_at IS NULL",
                   (now, outcome, spent, 0 if spent is None else 1, now, task, sid, fence))
        db.execute("UPDATE worker_runs SET finished_at=?, outcome=?, heartbeat_at=? WHERE"
                   " id=(SELECT worker_run_id FROM elastic_agents WHERE task=? AND sid=? AND fence=?)"
                   " AND finished_at IS NULL", (now, outcome, now, task, sid, fence))

    def _reconcile_expired(self, db, now, task: str | None) -> None:
        """Every expired lease is settled before any replacement is chosen: the
        lost agent's allowance is charged once as unknown spend (worst case),
        its run records are closed, the attempt is counted, and the sub-task
        fails or blocks if it has run out of attempts or vendors."""
        where, args = "owner IS NOT NULL AND lease_expires<=?", [now]
        if task:
            where += " AND task=?"
            args.append(task)
        for r in db.execute(f"SELECT * FROM elastic_subtasks WHERE {where}", args).fetchall():
            lost = db.execute("SELECT COALESCE(SUM(reserve_usd),0) FROM elastic_agents WHERE task=? AND sid=?"
                              " AND fence=? AND finished_at IS NULL", (r["task"], r["sid"], r["fence"])).fetchone()[0]
            self._finish_runs(db, r["task"], r["sid"], r["fence"], now, "lost", None)
            attempts = r["attempts"] + 1
            stage = r["stage"] if attempts < self.max_attempts else FAILED
            db.execute("UPDATE elastic_subtasks SET owner=NULL, lease_expires=0, attempts=?, stage=?,"
                       " unknown_calls=unknown_calls+?, unknown_usd=unknown_usd+?, updated_at=?"
                       " WHERE task=? AND sid=?",
                       (attempts, stage, 1 if lost else 0, lost, now, r["task"], r["sid"]))
            self.store._audit(db, r["task"], "elastic", "lease_lost", sid=r["sid"], fence=r["fence"],
                              charged_unknown_usd=lost, stage=stage)
            if stage == FAILED:
                self.store._audit(db, r["task"], "elastic", "subtask_failed", sid=r["sid"],
                                  reason="lease expired too often")
            else:
                self._block_if_stuck(db, r["task"], r["sid"], stage, now)

    def claim(self, agent: str, vendor: str, model: str, *, task: str | None = None,
              reserve_usd: float = MIN_AGENT_RESERVE_USD,
              runner: str = "local runtime") -> SubClaim | None:
        """Lease the most advanced sub-task this agent may work on, or None.
        Refused before anything is leased: a vendor that is not its model's
        (IdentityMismatch), a model that is not configured, and an allowance
        that is not a finite amount above zero (ValueError)."""
        vendor, model = identity(vendor, model)
        if self.models is not None and model not in self.models:
            raise IdentityMismatch(f"{model} is not a configured model")
        reserve_usd = allowance(reserve_usd)

        def fn(db):
            if self._stopped(db, task, agent, vendor):
                return None
            now = self.store.clock()
            self._reconcile_expired(db, now, task)
            where, args = "stage IN (?,?,?,?) AND owner IS NULL", list(ROLES)
            if task:
                where += " AND task=?"
                args.append(task)
            rows = db.execute(f"SELECT * FROM elastic_subtasks WHERE {where}", args).fetchall()
            if not rows:
                return None
            limits = {r[0]: r[1] for r in db.execute("SELECT task, max_agents FROM elastic_tasks")}
            live = {r[0]: r[1] for r in db.execute(
                "SELECT task, COUNT(*) FROM elastic_subtasks WHERE owner IS NOT NULL AND lease_expires>?"
                " GROUP BY task", (now,))}
            done = {(r[0], r[1]) for r in db.execute(
                "SELECT task, sid FROM elastic_subtasks WHERE stage=?", (DONE,))}
            stopped_tasks = {r[0][5:] for r in db.execute(
                "SELECT scope FROM stops WHERE scope LIKE 'task:%'")}
            eligible = []
            for r in rows:
                if r["task"] in stopped_tasks:
                    continue
                if live.get(r["task"], 0) >= limits.get(r["task"], 0):
                    continue                     # the plan's agent limit, enforced here
                if not set(json.loads(r["depends_on"])) <= {s_ for t, s_ in done if t == r["task"]}:
                    continue
                if r["budget_usd"] - self._committed(r) < reserve_usd - 1e-9:
                    continue
                builders, checkers = self._touched(db, r["task"], r["sid"])
                if not self._allowed(r["stage"], (vendor, model), builders, checkers):
                    continue
                eligible.append(r)
            if not eligible:
                return None
            row = max(eligible, key=lambda r: (PRIORITY[r["stage"]], -r["created_at"],
                                               -int(r["sid"][1:]) if r["sid"][1:].isdigit() else 0))
            fence = row["fence"] + 1
            expires = now + self.lease_ttl
            db.execute("UPDATE elastic_subtasks SET owner=?, vendor=?, lease_expires=?, fence=?,"
                       " updated_at=? WHERE task=? AND sid=?",
                       (agent, vendor, expires, fence, now, row["task"], row["sid"]))
            # Participation is recorded when the lease is issued: an agent that
            # was allowed to work counts towards independence even if it is lost.
            db.execute("INSERT INTO elastic_touches(task,sid,role,vendor,model,agent,ts,fence)"
                       " VALUES (?,?,?,?,?,?,?,?)",
                       (row["task"], row["sid"], row["stage"], vendor, model, agent, now, fence))
            run_id = db.execute(
                "INSERT INTO worker_runs (task,agent_id,function,provider,vendor,model,runner,"
                "started_at,heartbeat_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (f"{row['task']}#{row['sid']}", agent, TOWER_FUNCTION[row["stage"]],
                 vendor, vendor, model, runner,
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

    @staticmethod
    def _lease(db, claim: SubClaim):
        """The lease as issued (R2-F2): role, vendor, model and agent come from
        here, never from the caller. A claim that does not match it is refused."""
        lease = db.execute("SELECT * FROM elastic_agents WHERE task=? AND sid=? AND fence=?",
                           (claim.task, claim.sid, claim.fence)).fetchone()
        if lease is None or (lease["agent_id"], lease["role"], lease["vendor"], lease["model"]) != (
                claim.agent, claim.role, claim.vendor, claim.model):
            raise StaleLease(f"{claim.task}#{claim.sid}: the claim does not match the issued lease")
        return lease

    def _true_up(self, db, claim, lease, spent_usd) -> None:
        """A lease that cancel settled at its worst case, reported afterwards
        with a known spend: the worst case is replaced by that spend, once."""
        if spent_usd is None or lease["outcome"] != "cancelled" or lease["spend_known"]:
            return
        db.execute("UPDATE elastic_agents SET spent_usd=?, spend_known=1 WHERE task=? AND sid=? AND fence=?",
                   (spent_usd, claim.task, claim.sid, claim.fence))
        # Portable SQL (SQLite and Postgres): no two-argument MAX.
        db.execute("UPDATE elastic_subtasks SET spent_usd=spent_usd+?,"
                   " unknown_calls=CASE WHEN unknown_calls>0 THEN unknown_calls-1 ELSE 0 END,"
                   " unknown_usd=CASE WHEN unknown_usd>? THEN unknown_usd-? ELSE 0 END WHERE task=? AND sid=?",
                   (spent_usd, lease["reserve_usd"], lease["reserve_usd"], claim.task, claim.sid))
        self.store._audit(db, claim.task, claim.agent, "elastic_settle_known", sid=claim.sid,
                          fence=claim.fence, usd=spent_usd)

    def release_unstarted(self, claim: SubClaim, reason: str = "budget refused") -> None:
        """A lease whose agent never started (the budget gate refused it before
        any paid call): close it with no charge and no attempt, and take back
        its participation, so the vendor stays eligible (R2-F5). A lease that
        may have started is never released this way."""
        def fn(db):
            lease = self._lease(db, claim)
            if lease["finished_at"] is not None:
                return
            now = self.store.clock()
            self._finish_runs(db, claim.task, claim.sid, claim.fence, now, reason, 0.0)
            db.execute("DELETE FROM elastic_touches WHERE task=? AND sid=? AND fence=?",
                       (claim.task, claim.sid, claim.fence))
            db.execute("UPDATE elastic_subtasks SET owner=NULL, lease_expires=0, updated_at=?"
                       " WHERE task=? AND sid=? AND owner=? AND fence=?",
                       (now, claim.task, claim.sid, claim.agent, claim.fence))
            self.store._audit(db, claim.task, claim.agent, "elastic_release_unstarted",
                              sid=claim.sid, fence=claim.fence, reason=reason)
        self.store._tx(fn)

    @staticmethod
    def _allowance(db, claim: SubClaim) -> float:
        """The allowance stored when the lease was issued, never the caller's."""
        row = db.execute("SELECT reserve_usd FROM elastic_agents WHERE task=? AND sid=? AND fence=?",
                         (claim.task, claim.sid, claim.fence)).fetchone()
        if row is None:
            raise StaleLease(f"{claim.task}#{claim.sid}")
        return row[0]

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

    def abandon(self, claim: SubClaim, *, spent_usd: float | None, outcome: str = "cancelled") -> None:
        """Finalise a lease without applying any result (a stop, a cancel, or a
        refused budget reservation), exactly once: the actual spend if known,
        else the reserved worst case, and both run records closed."""
        if spent_usd is not None and (not math.isfinite(spent_usd) or spent_usd < 0):
            raise ValueError("spent_usd must be a known non-negative amount or None")

        def fn(db):
            lease = self._lease(db, claim)
            if lease["finished_at"] is not None:
                self._true_up(db, claim, lease, spent_usd)
                return                             # already settled (R2-F4)
            now = self.store.clock()
            row = self._row(db, claim)
            self._finish_runs(db, claim.task, claim.sid, claim.fence, now, outcome, spent_usd)
            db.execute("UPDATE elastic_subtasks SET spent_usd=spent_usd+?, unknown_calls=unknown_calls+?,"
                       " unknown_usd=unknown_usd+?, updated_at=? WHERE task=? AND sid=?",
                       (spent_usd or 0.0, 1 if spent_usd is None else 0,
                        self._allowance(db, claim) if spent_usd is None else 0.0, now, claim.task, claim.sid))
            if row is not None and row["owner"] == claim.agent and row["fence"] == claim.fence:
                db.execute("UPDATE elastic_subtasks SET owner=NULL, lease_expires=0 WHERE task=? AND sid=?",
                           (claim.task, claim.sid))
            self.store._audit(db, claim.task, claim.agent, "elastic_abandon", sid=claim.sid,
                              fence=claim.fence, outcome=outcome, usd=spent_usd)
        self.store._tx(fn)

    def complete(self, claim: SubClaim, outcome: str, *, spent_usd: float | None,
                 branch: str | None = None, head_sha: str | None = None,
                 summary: str = "") -> str:
        """Record a result under the lease. Idempotent: the same result for the
        same lease, sent twice, is recorded once. ``spent_usd`` None means the
        charge is unknown: it stays counted at its worst case.

        Checks are bound to one immutable commit: a passing build must name the
        exact ``head_sha`` it built, and only a build may set it. A passing check
        must name the commit it checked: none is an error, and a different one
        is a rejection (the candidate changed). A
        reported spend above the lease's allowance is recorded as reported,
        the sub-task stops (``failed``) and the overrun is flagged for review."""
        if outcome not in (PASS, REJECT, ERROR):
            raise ValueError(outcome)
        if spent_usd is not None and (not math.isfinite(spent_usd) or spent_usd < 0):
            raise ValueError("spent_usd must be a known non-negative amount or None")
        if head_sha is not None and not _SHA.fullmatch(str(head_sha)):
            raise ValueError("head_sha must be a full commit SHA")

        def fn(db):
            row = self._row(db, claim)
            if row is None:
                raise StaleLease(f"{claim.task}#{claim.sid}")
            if row["last_fence"] == claim.fence:
                return row["stage"]  # already recorded
            lease = self._lease(db, claim)         # R2-F2: role and identity as issued
            if lease["finished_at"] is not None:
                # Settled by cancel, abandon or expiry (R2-F4): no second charge
                # and no change of stage. Only a cancel's worst case may be
                # replaced, once, by the spend the agent reports afterwards.
                if lease["outcome"] == "cancelled" and not lease["spend_known"] and spent_usd is not None:
                    self._true_up(db, claim, lease, spent_usd)
                    db.execute("UPDATE elastic_subtasks SET last_fence=? WHERE task=? AND sid=?",
                               (claim.fence, claim.task, claim.sid))
                    return row["stage"]
                raise StaleLease(f"{claim.task}#{claim.sid}: the lease was already settled")
            stopped = (self._stopped(db, claim.task, lease["agent_id"], lease["vendor"])
                       or row["stage"] == CANCELLED)
            if not stopped:
                row = self._check(db, claim)
            elif row["fence"] != claim.fence or row["owner"] not in (claim.agent, None):
                raise StaleLease(f"{claim.task}#{claim.sid}")
            now = self.store.clock()
            spent = row["spent_usd"] + (spent_usd or 0.0)
            unknown = row["unknown_calls"] + (1 if spent_usd is None else 0)
            reserved = self._allowance(db, claim)
            unknown_usd = row["unknown_usd"] + (reserved if spent_usd is None else 0.0)
            new_branch, new_sha = row["branch"], row["head_sha"]
            eff = outcome
            role = lease["role"]
            if role == BUILD and outcome == PASS:
                if head_sha is None or not branch:
                    eff = ERROR                    # a build that names no commit cannot be checked
                else:
                    new_branch, new_sha = branch, head_sha
            elif role in CHECK_ROLES and outcome == PASS and head_sha is None:
                eff = ERROR                        # a check that names no commit proves nothing
            elif role in CHECK_ROLES and outcome == PASS and head_sha != row["head_sha"]:
                eff = REJECT                       # checked a different commit than the candidate
            overrun = spent_usd is not None and spent_usd > reserved + 1e-9
            attempts = row["attempts"]
            if stopped:
                stage = CANCELLED
            elif overrun:
                stage = FAILED
                self.store._audit(db, claim.task, claim.agent, "allowance_overrun", sid=claim.sid,
                                  allowance=reserved, reported=spent_usd, flag="review")
            elif eff == PASS:
                stage = NEXT[role]
            elif eff == REJECT and role in CHECK_ROLES:
                attempts += 1
                stage = BUILD if attempts < self.max_attempts else FAILED
                new_sha = None                     # the candidate is rebuilt; old checks do not carry over
            else:
                attempts += 1
                stage = role if attempts < self.max_attempts else FAILED
            db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0,"
                       " attempts=?, spent_usd=?, unknown_calls=?, unknown_usd=?, branch=?,"
                       " head_sha=?, last_fence=?, last_result=?, updated_at=?"
                       " WHERE task=? AND sid=?",
                       (stage, attempts, spent, unknown, unknown_usd, new_branch, new_sha, claim.fence,
                        json.dumps({"role": role, "outcome": eff,
                                    "summary": summary[:500]}), now, claim.task, claim.sid))
            self._finish_runs(db, claim.task, claim.sid, claim.fence, now, eff, spent_usd)
            self.store._audit(db, claim.task, claim.agent, "elastic_complete", sid=claim.sid,
                              role=role, outcome=eff, stage=stage,
                              usd=spent_usd, vendor=claim.vendor)
            if stage in ROLES:
                stage = self._block_if_stuck(db, claim.task, claim.sid, stage, now)
            return stage
        return self.store._tx(fn)

    def requeue_conflict(self, task: str, sid: str, reason: str, rebuild_base: str | None = None) -> str:
        """Merge-back found a conflict: rebuild this sub-task on top of the
        exact integration commit ``rebuild_base``. Its finished dependants are
        invalidated too (they go back to be rebuilt on the new result), and
        every conflict counts towards the retry limit."""
        if rebuild_base is not None and not _SHA.fullmatch(rebuild_base):
            raise ValueError("rebuild_base must be a full commit SHA")

        def fn(db):
            now = self.store.clock()
            row = db.execute("SELECT * FROM elastic_subtasks WHERE task=? AND sid=?", (task, sid)).fetchone()
            if row is None or row["stage"] != DONE:
                return row["stage"] if row else "missing"
            attempts = row["attempts"] + 1
            stage = BUILD if attempts < self.max_attempts else FAILED
            db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0, attempts=?,"
                       " conflicts=conflicts+1, rebuild_base=?, head_sha=NULL, last_fence=NULL, updated_at=?"
                       " WHERE task=? AND sid=?", (stage, attempts, rebuild_base, now, task, sid))
            # Dependants (direct and indirect) that already finished are no
            # longer valid on top of a rebuilt prerequisite.
            rows = db.execute("SELECT sid, depends_on, stage FROM elastic_subtasks WHERE task=?", (task,)).fetchall()
            changed = {sid}
            grew = True
            while grew:
                grew = False
                for r in rows:
                    if r["sid"] not in changed and set(json.loads(r["depends_on"])) & changed:
                        changed.add(r["sid"])
                        grew = True
            for d in sorted(changed - {sid}):
                # R2-F6: a dependant's lease in flight (a build included) was
                # issued against the old prerequisite. It is settled at its
                # worst case and fenced off: its late result is refused, and
                # the dependant is claimed afresh against the rebuilt one.
                dep = db.execute("SELECT * FROM elastic_subtasks WHERE task=? AND sid=?", (task, d)).fetchone()
                if dep["stage"] not in (BUILD, REVIEW, REDTEAM, VERIFY, DONE):
                    continue
                lost = 0.0
                for a in db.execute("SELECT fence, reserve_usd FROM elastic_agents WHERE task=? AND sid=?"
                                    " AND finished_at IS NULL", (task, d)).fetchall():
                    self._finish_runs(db, task, d, a["fence"], now, "invalidated", None)
                    lost += a["reserve_usd"]
                db.execute("UPDATE elastic_subtasks SET stage=?, owner=NULL, lease_expires=0, fence=fence+1,"
                           " head_sha=NULL, last_fence=NULL, rebuild_base=?, unknown_calls=unknown_calls+?,"
                           " unknown_usd=unknown_usd+?, updated_at=? WHERE task=? AND sid=?",
                           (BUILD, rebuild_base, 1 if lost else 0, lost, now, task, d))
            self.store._audit(db, task, "elastic", "requeue_conflict", sid=sid, reason=reason[:200],
                              rebuild_base=rebuild_base, invalidated=sorted(changed - {sid}), stage=stage)
            return stage
        return self.store._tx(fn)

    def rebuild_base(self, claim: SubClaim) -> str | None:
        """The exact commit a builder must start from (after a merge-back conflict)."""
        with self.store._lock:
            r = self.store.db.execute("SELECT rebuild_base FROM elastic_subtasks WHERE task=? AND sid=?",
                                      (claim.task, claim.sid)).fetchone()
        return r[0] if r else None

    # reading
    def budget_usd(self, task: str) -> float:
        """The whole task's budget, as planned."""
        with self.store._lock:
            r = self.store.db.execute("SELECT budget_cents FROM elastic_tasks WHERE task=?", (task,)).fetchone()
        return r[0] / 100 if r else 0.0

    def subtasks(self, task: str) -> list[dict]:
        with self.store._lock:
            return [dict(r) for r in self.store.db.execute(
                "SELECT * FROM elastic_subtasks WHERE task=? ORDER BY created_at, sid", (task,))]

    def finished(self, task: str) -> bool:
        rows = self.subtasks(task)
        return bool(rows) and all(r["stage"] in (DONE, FAILED, CANCELLED, BLOCKED) for r in rows)

    def counts(self, task: str | None = None) -> dict:
        now = self.store.clock()
        q = "SELECT * FROM elastic_subtasks" + (" WHERE task=?" if task else "")
        with self.store._lock:
            rows = self.store.db.execute(q, (task,) if task else ()).fetchall()
        # R2-F8: "ready" uses the claim's own tests (prerequisites done, no
        # lease, at least the smallest allowance left); the rest is said apart.
        stage = {(r["task"], r["sid"]): r["stage"] for r in rows}
        leased = ready = waiting = unaffordable = stuck = 0
        for r in rows:
            if r["stage"] not in ROLES:
                continue
            deps = [stage.get((r["task"], d)) for d in json.loads(r["depends_on"])]
            if r["owner"] and r["lease_expires"] > now:
                leased += 1
            elif any(d in (FAILED, BLOCKED, CANCELLED, None) for d in deps):
                stuck += 1                         # a prerequisite will never be done: a person decides
            elif any(d != DONE for d in deps):
                waiting += 1
            elif r["budget_usd"] - self._committed(r) < MIN_AGENT_RESERVE_USD - 1e-9:
                unaffordable += 1
            else:
                ready += 1
        open_ = sum(1 for r in rows if r["stage"] in ROLES)
        return {"open": open_, "leased": leased, "ready": ready, "waiting": waiting,
                "budget_exhausted": unaffordable, "blocked_by_prerequisite": stuck,
                "done": sum(1 for r in rows if r["stage"] == DONE),
                "failed": sum(1 for r in rows if r["stage"] == FAILED),
                "blocked": sum(1 for r in rows if r["stage"] == BLOCKED),
                "cancelled": sum(1 for r in rows if r["stage"] == CANCELLED)}


# -- the worker -------------------------------------------------------------
AgentFn = Callable[[SubClaim, Callable[[], SubClaim]], dict]


class LeaseMeter:
    """What ``agent_fn`` gets as ``beat``: calling it keeps the lease;
    ``charge(usd)`` must be called before each paid call with that call's most
    it can cost. The charge is refused (AllowanceExceeded) before the call is
    made when it would pass the lease's allowance or the shared budget gate
    (``gate(claim, usd)``, for example the weekly reservation) says no, so the
    allowance is a hard limit, not an overrun found afterwards (R2-F1)."""

    def __init__(self, queue: "ElasticQueue", claim: SubClaim,
                 gate: Callable[[SubClaim, float], bool] | None):
        self.queue, self.claim, self.gate = queue, claim, gate
        self.charged = 0.0

    def __call__(self) -> SubClaim:
        self.claim = self.queue.heartbeat(self.claim)
        return self.claim

    def charge(self, usd: float) -> None:
        usd = allowance(usd)
        if self.charged + usd > self.claim.reserve_usd + 1e-9:
            raise AllowanceExceeded(f"{self.claim.task}#{self.claim.sid}: the lease's allowance is spent")
        if self.gate is not None and not self.gate(self.claim, usd):
            raise AllowanceExceeded(f"{self.claim.task}#{self.claim.sid}: the budget gate refused the call")
        self.charged += usd


def worker_loop(queue: ElasticQueue, agent_fn: AgentFn, *, agent: str, vendor: str, model: str,
                task: str | None = None, runner: str = "local runtime",
                reserve_usd: float = MIN_AGENT_RESERVE_USD, max_claims: int | None = None,
                idle_exit: bool = True, sleep: Callable[[float], None] = time.sleep,
                poll_seconds: float = 5.0, reserve: Callable[[SubClaim], bool] | None = None,
                call_gate: Callable[[SubClaim, float], bool] | None = None,
                offline: bool = False) -> dict:
    """One worker: claim, work (calling ``beat`` to keep the lease), record,
    repeat. ``agent_fn`` returns ``{"outcome", "spent_usd", "branch",
    "head_sha", "summary"}``; an exception counts as an error with an unknown
    charge. Stops on the stop switches, on an empty queue (``idle_exit``) or
    after ``max_claims``.

    ``reserve`` is the authoritative budget gate (for example the runtime's
    weekly reservation): it is asked before any paid work with the lease's
    allowance; a refusal releases the lease unspent and stops this worker.
    A stop or cancel during the work finalises the lease exactly once
    (actual spend if the agent reported it, else the reserved worst case).

    R2-F1: a paid worker must have the budget gate (``reserve``); only an
    explicitly ``offline`` worker (simulations, tests) may run without it.
    ``beat.charge(usd)`` is checked against the lease's allowance and
    ``call_gate`` before each paid call. A refused charge ends the work as an
    error with what was charged so far as its known spend."""
    if reserve is None and not offline:
        raise ValueError("a paid worker needs the budget gate (reserve); pass offline=True only "
                         "for work that makes no paid call")
    stats = {"claims": 0, "passed": 0, "rejected": 0, "errors": 0, "stale": 0, "cancelled": 0, "refused": 0}
    while max_claims is None or stats["claims"] < max_claims:
        claim = queue.claim(agent, vendor, model, task=task, reserve_usd=reserve_usd, runner=runner)
        if claim is None:
            if idle_exit or queue.store.stopped("elastic"):
                break
            sleep(poll_seconds)
            continue
        stats["claims"] += 1
        beat = LeaseMeter(queue, claim, call_gate)
        holder = beat.__dict__                    # holder["claim"] is the live lease
        if reserve is not None and not reserve(claim):
            # Nothing ran: no charge, no attempt, and the vendor stays eligible (R2-F5).
            queue.release_unstarted(claim, "budget refused")
            stats["refused"] += 1
            break
        try:
            result = agent_fn(claim, beat) or {}
            outcome = result.get("outcome", ERROR)
            spent = result.get("spent_usd")
        except AllowanceExceeded as exc:
            result, outcome, spent = {"summary": str(exc)}, ERROR, beat.charged
        except Cancelled as exc:
            reported = getattr(exc, "spent_usd", None)
            queue.abandon(holder["claim"], spent_usd=reported, outcome="cancelled")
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
    base_for_rebuild: str | None = None   # the integration commit the first conflict rebuilds on
    bases: dict = field(default_factory=dict)  # sid -> the exact tip its own merge was tried on (R2-F7)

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
_INTEGRATION = re.compile(r"elastic/[A-Za-z0-9][A-Za-z0-9._-]{0,99}-[0-9a-f]{12}/combined")


def integration_branch(task: str) -> str:
    """The one branch a task's sub-tasks are combined on."""
    # The readable part can collide (issue#10, issue-10); the digest of the
    # whole key cannot (R2-F10).
    slug = re.sub(r'[^A-Za-z0-9._-]+', '-', task).strip('-.')[:80] or "task"
    return f"elastic/{slug}-{hashlib.sha256(task.encode()).hexdigest()[:12]}/combined"


def integrate(repo_dir: str, base: str, into: str, rows: list[dict],
              git: Callable[..., subprocess.CompletedProcess] | None = None) -> Integration:
    """Merge every done sub-task's branch, in dependency order, into one new
    branch ``into`` made from ``base``. A conflicting merge is aborted and that
    sub-task is reported, so the caller can rebuild it on top. Nothing is
    pushed: the caller pushes ``into`` and opens the single PR.

    ``into`` must be a task's own integration branch
    (``elastic/<task>/combined``). Anything else, ``main`` and ``staging``
    included, is refused before any Git command runs."""
    for name in (base, into):
        if not _BRANCH.fullmatch(name) or name.startswith("-"):
            raise ValueError(f"unsafe branch name: {name!r}")
    if not _INTEGRATION.fullmatch(into) or ".." in into or into == base:
        raise ValueError(f"not a task's integration branch: {into!r}")

    def run(*args, check=True):
        if git:
            return git(*args, check=check)
        return subprocess.run(["git", "-C", repo_dir, *args], check=check,
                              capture_output=True, text=True)
    out = Integration(into)
    run("checkout", "-q", "-B", into, base)
    for r in merge_order(rows):
        sha = r.get("head_sha")
        if not sha or not _SHA.fullmatch(str(sha)):
            out.missing.append(r["sid"])
            continue
        # Merge the exact commit that reached verified state, never the
        # branch's current tip: a branch that moved after verification is
        # not merged.
        res = run("merge", "--no-ff", "-q", "-m", f"elastic: merge {r['sid']} ({sha[:12]})", sha, check=False)
        if res.returncode == 0:
            out.merged.append(r["sid"])
        else:
            run("merge", "--abort", check=False)
            out.conflicts.append(r["sid"])
            tip = (getattr(run("rev-parse", "HEAD", check=False), "stdout", "") or "").strip() or None
            out.bases[r["sid"]] = tip
            if not out.base_for_rebuild:
                out.base_for_rebuild = tip
    return out


def merge_back(queue: ElasticQueue, task: str, repo_dir: str, base: str, into: str,
               git=None) -> Integration | None:
    """When every sub-task of ``task`` is done: combine them into ``into``.
    Conflicting sub-tasks go back to be rebuilt on top, and the task is not
    ready until a later merge-back is clean. Returns None while sub-tasks are
    still open or the task was cancelled or failed (a person decides then)."""
    if into != integration_branch(task):
        raise ValueError(f"{into!r} is not the integration branch of {task}")
    rows = queue.subtasks(task)
    if not rows or any(r["stage"] != DONE for r in rows):
        return None
    out = integrate(repo_dir, base, into, rows, git=git)
    def exact(sha):
        return sha if sha and _SHA.fullmatch(sha) else None
    for sid in out.conflicts + out.missing:
        # Each conflict rebuilds on the tip its own merge met, which holds
        # every merge before it (R2-F7); a missing commit on the first.
        base = exact(out.bases.get(sid)) if sid in out.conflicts else exact(out.base_for_rebuild)
        queue.requeue_conflict(task, sid, "merge-back: " + ("conflict" if sid in out.conflicts
                                                            else "no verified commit recorded"),
                               rebuild_base=base)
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
    queue = ElasticQueue(store, vendors=vendors)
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
                           branch=f"elastic/{seed_task.replace('#', '-')}/{c.sid}",
                           head_sha=hashlib.sha1(f"{seed_task}/{c.sid}".encode()).hexdigest())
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
