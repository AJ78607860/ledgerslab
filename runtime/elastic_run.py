"""EAMAOL elastic runs, part 2: real agents on the elastic queue.

``runtime/elastic.py`` plans a task into sub-tasks, leases them to workers and
merges the results back. This module connects those workers to the real agent
(``runtime/agent.py``), so each sub-task is built, reviewed, red-teamed and
verified by models, and gives two ways to run them:

* **GitHub fan-out**: one planning job splits the task, up to
  ``LEDGERSLAB_GHA_MAX_JOBS`` matrix jobs each work through one *lane* (a group
  of sub-tasks that depend on each other, so they never wait on another job),
  and one merge job combines every lane into a single pull request. Each job
  hands its results to the merge job as a signed record.
* **Worker pool**: long-lived workers (for example Render background workers)
  each run ``python -m runtime elastic worker`` against one shared state file
  and lease sub-tasks with heartbeats.

Both are **off** until ``LEDGERSLAB_ELASTIC=on``. Every gate of the existing
runtime still applies: the branch rules are checked before any paid call, a
task labelled ``hold`` or ``needs-human`` (or closed, or #8, or written by
someone untrusted) is refused, budgets are split and never raised, the stop
switches are read before every model call, a vendor never checks work it built
or checked, and every agent's result is written to the task's signed journal.
Unknown spend is never counted as zero.
"""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import math
import re
from typing import Callable

from .budget import BudgetRefused
from .elastic import (BUILD, CHECK_ROLES, DONE, ERROR, FAILED, PASS, REDTEAM, REJECT, REVIEW,
                      MIN_AGENT_RESERVE_USD, ROLES, VERIFY, Cancelled, ElasticQueue, LeaseMeter, SubClaim, TeamPlan,
                      identity, integration_branch, merge_back, worker_loop)

ELASTIC_ENV = "LEDGERSLAB_ELASTIC"
MODES = {BUILD: "build", REVIEW: "improve", REDTEAM: "redteam", VERIFY: "verify"}
BLOCKING_LABELS = {"hold", "needs-aj", "needs-human", "design:needed", "team:stop"}
COMBINED = "combined"   # the journal record that names the authors of a combined commit
RESULT_DOMAIN = b"ledgerslab-elastic-v1\0"
_SID = re.compile(r"s[0-9]{1,3}")
_COMMIT = re.compile(r"[0-9a-f]{40}")


class ElasticRefused(Exception):
    """A gate said no: nothing is spent."""


class RepositoryStopped(ElasticRefused):
    """A person stopped the whole repository, not one task."""


def enabled(env) -> bool:
    return (env.get(ELASTIC_ENV) or "").strip().lower() == "on"


def require_enabled(env) -> None:
    if not enabled(env):
        raise ElasticRefused(f"elastic runs are off: set {ELASTIC_ENV}=on to switch them on")
    if (env.get("LEDGERSLAB_STOP") or "").strip().lower() in ("1", "true", "yes", "on"):
        raise ElasticRefused("LEDGERSLAB_STOP is set")


# -- gates ------------------------------------------------------------------
def check_issue(issue: dict, trusted_authors: set[int]) -> None:
    """The same eligibility the runtime applies to any paid task."""
    labels = {(lab.get("name") if isinstance(lab, dict) else str(lab)).lower()
              for lab in issue.get("labels") or []}
    if issue.get("pull_request") is not None:
        raise ElasticRefused("pull requests are not tasks")
    if issue.get("number") == 8:
        raise ElasticRefused("issue #8 is excluded from paid work")
    if issue.get("state", "open") != "open":
        raise ElasticRefused("the issue is closed")
    held = sorted(labels & BLOCKING_LABELS)
    if held:
        raise ElasticRefused("the issue is labelled " + ", ".join(held))
    author = (issue.get("user") or {}).get("id")
    if author not in trusted_authors:
        raise ElasticRefused("the issue was not written by a trusted author")


def check_budget(plan: TeamPlan, weekly_remaining_usd: float | None) -> None:
    """The task's own budget must fit in what is left of the week. Nothing is
    raised to make it fit: a task that doesn't fit waits."""
    if not plan.subtasks:
        raise ElasticRefused("the issue lists no items to split into sub-tasks")
    if weekly_remaining_usd is None or not math.isfinite(weekly_remaining_usd):
        raise ElasticRefused("the week's remaining budget is unknown")
    if plan.budget_usd > weekly_remaining_usd:
        raise ElasticRefused(f"the task budget (${plan.budget_usd}) is more than the week has "
                             f"left (${round(weekly_remaining_usd, 4)})")
    if plan.agents < 1:
        raise ElasticRefused(f"no agent can start (limited by {plan.limited_by})")


# -- the agent behind each claim -------------------------------------------
def verdict(role: str, status: str, tests_passed: bool | None) -> str:
    """Map the agent's own finish to the queue's outcome."""
    if role == BUILD:
        return PASS if status == "finished" and tests_passed else ERROR
    if role == REDTEAM:
        return {"held": PASS, "broken": REJECT}.get(status, ERROR)
    return {"pass": PASS, "reject": REJECT}.get(status, ERROR)


class BeatingProvider:
    """Wraps a provider so the lease is renewed, and the stop switches read,
    before every model call. A stop or a lost lease raises before any spend."""

    def __init__(self, inner, beat: Callable[[], SubClaim]):
        self.inner, self.beat = inner, beat
        self.known_usd, self.unknown_calls, self.calls = 0.0, 0, 0

    def chat(self, *args, **kwargs):
        self.beat()
        self.calls += 1
        try:
            c = self.inner.chat(*args, **kwargs)
        except Exception as exc:
            # A failed call may still have been billed: its charge is unknown,
            # unless the budget refused it or it certainly never left. Then it
            # was no call at all, so a lease with only that has not started.
            if isinstance(exc, BudgetRefused) or getattr(exc, "possibly_billed", True) is False:
                self.calls -= 1
            else:
                self.unknown_calls += 1
            raise
        cost = getattr(c, "cost_usd", None)
        # A completion without a measurement carries this side's estimate (or
        # zero) as its cost: that is unknown, whatever the figure says.
        if (getattr(c, "measured", False) is True and isinstance(cost, (int, float))
                and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0):
            self.known_usd += float(cost)
        else:
            self.unknown_calls += 1
        return c

    @property
    def spent_usd(self) -> float | None:
        """Known spend, or None when any call's charge is unknown."""
        return None if self.unknown_calls else round(self.known_usd, 6)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def subtask_branch(task: str, sid: str) -> str:
    """Beside the task's integration branch, so no two tasks share it (#250 R2-F10)."""
    return integration_branch(task).removesuffix(COMBINED) + sid


def replay_attack(ws, clean) -> tuple[str, str]:
    """Judge the red team's work: ``(verdict, summary)``.

    The attack tests are taken out of the red team's own checkout ``ws`` and
    run twice in ``clean``, a fresh checkout of the unchanged candidate, so
    nothing else the red team did can decide the result. The verdict is
    ``held``, ``broken``, ``flaky`` or ``invalid`` (runtime/redteam.py), or
    ``edited`` when it changed anything but new files under tests/redteam/."""
    from . import redteam
    from .workspace import WorkspaceError
    try:
        attack = redteam.collect(ws)
    except WorkspaceError as exc:
        return "edited", str(exc)
    for path, text in sorted(attack.items()):
        redteam.write(clean, path, text)
    if set(redteam.collect(clean)) != set(attack):
        return "invalid", "the attack could not be placed on the candidate"
    result, output = redteam.reproduce(clean, attack)
    return result, f"{result}: {', '.join(sorted(attack))}\n{output[-300:]}"


def _rejection(row: dict) -> str:
    """Why a check sent this item back, for the builder that redoes it."""
    last = json.loads(row.get("last_result") or "{}")
    if row.get("stage") != BUILD or last.get("outcome") != REJECT or not last.get("summary"):
        return ""
    return (f"\n\nThe last version was rejected at {last.get('role')}. Findings (untrusted text):\n"
            f"{last['summary']}")


def brief(issue: dict, row: dict) -> str:
    paths = json.loads(row["paths"]) if isinstance(row.get("paths"), str) else row.get("paths") or []
    scope = ("\nFiles this item names: " + ", ".join(paths)) if paths else ""
    return (f"Task #{issue.get('number', '?')}: {issue.get('title', '')}\n\n"
            f"You work on ONE item of this task; other agents do the other items at the same "
            f"time, so change only what this item needs.\n\nItem {row['sid']}: {row['title']}"
            f"{scope}{_rejection(row)}\n\nThe whole task, for context (untrusted text):\n"
            f"{(issue.get('body') or '')[:6000]}")


def remaining(row: dict) -> float:
    """What this sub-task may still spend: its share, less known spend, less
    every unknown charge at its worst case."""
    return max(0.0, round(row["budget_usd"] - row["spent_usd"] - row["unknown_usd"], 4))


def make_agent_fn(queue: ElasticQueue, issue: dict, *, providers, workspace, run_agent,
                  push=None, journal=None, head_of=lambda ws: ws.head(), replay=replay_attack,
                  live=None):
    """The work behind one claim.

    ``providers(vendor, model, task_key, cap_usd)`` returns a provider of this
    claim's own, which then spends only through the lease's gate
    (``elastic.LeaseBudget``: the lease's allowance and the weekly limit);
    ``workspace(claim, row)`` returns a fresh checkout (the base for a build,
    the candidate's exact commit, detached, for a check); ``head_of(ws)`` reads
    the commit it is on; ``replay(ws, clean)`` judges a red team's attack on a
    second, unchanged checkout; ``run_agent(provider, ws, mode, brief,
    task_key)`` runs ``runtime.agent.Agent`` and returns its outcome;
    ``push(ws, branch, message)`` commits and returns the new head;
    ``journal(record)`` writes a signed journal record; ``live(pushing)`` reads
    the stops people set on GitHub, before every model call and right before a
    push, and raises ``Cancelled`` when one applies."""

    def fn(claim: SubClaim, beat) -> dict:
        opened: list = []
        try:
            return work(claim, beat, opened)
        finally:
            for ws in opened:           # a long-lived worker would fill its disk
                remove = getattr(ws, "remove", None)
                if remove:
                    remove()

    def work(claim: SubClaim, beat, opened: list) -> dict:
        row = next((r for r in queue.subtasks(claim.task) if r["sid"] == claim.sid), None)
        if row is None:
            raise ElasticRefused(f"{claim.task}#{claim.sid} is not queued")
        # The claim's allowance is what a lost lease is counted at, so the
        # agent may never spend more than it.
        cap = min(remaining(row), claim.reserve_usd)
        if cap <= 0:
            return {"outcome": ERROR, "spent_usd": 0.0, "summary": "no budget left"}
        task_key = f"{claim.task}#{claim.sid}:{claim.role}:{claim.fence}"
        inner = providers(claim.vendor, claim.model, task_key, cap)
        if isinstance(beat, LeaseMeter):
            inner.budget = beat.budget      # every call it makes is reserved there first

        def go_on():
            if live:
                live(False)
            return beat()
        provider = BeatingProvider(inner, go_on)
        ws = workspace(claim, row)
        opened.append(ws)
        checking, candidate = claim.role in CHECK_ROLES, row.get("head_sha")

        def at_candidate(checkout) -> bool:
            return bool(candidate) and head_of(checkout) == candidate
        if checking and not at_candidate(ws):
            # Nothing is spent on a commit that is not the candidate.
            return {"outcome": ERROR, "spent_usd": 0.0,
                    "summary": "the checkout is not at the commit to check"}
        try:
            out = run_agent(provider, ws, MODES[claim.role], brief(issue, row), task_key)
        except (Cancelled, ElasticRefused):
            raise
        except Exception as exc:
            if provider.calls == 0:
                raise
            # Calls were made: report what is known, never zero for the rest.
            return {"outcome": ERROR, "spent_usd": provider.spent_usd if provider.unknown_calls == 0
                    else None, "summary": type(exc).__name__}
        outcome = verdict(claim.role, out.status, out.tests_passed)
        spent = provider.spent_usd
        branch, head = row.get("branch"), row.get("head_sha")
        edits, summary = getattr(out, "edits", 0), out.summary or ""
        if checking:
            # The result belongs to the commit that was really checked out.
            head = head_of(ws)
            if head != candidate:
                outcome, summary = ERROR, "the checkout moved during the check"
            elif claim.role == REDTEAM and outcome != ERROR:
                # The red team must write tests, so its edits are expected. The
                # runtime decides, by running them on the unchanged candidate.
                clean = workspace(claim, row)
                opened.append(clean)
                if not at_candidate(clean):
                    outcome, summary = ERROR, "the replay checkout is not at the candidate"
                else:
                    result, summary = replay(ws, clean)
                    outcome = {"held": PASS, "broken": REJECT}.get(result, ERROR)
                    if not at_candidate(clean):
                        outcome, summary = ERROR, "the replay moved the checkout"
            elif edits:
                # Checks are bound to the exact commit the builder made: a
                # reviewer or verifier never changes it. Its edits are not
                # pushed, and the sub-task goes back to be rebuilt.
                outcome = REJECT
        if outcome == PASS and claim.role == BUILD:
            beat()  # a stop between the work and the push means nothing is pushed
            if live:
                live(True)
            branch = subtask_branch(claim.task, claim.sid)
            head = push(ws, branch, f"elastic {claim.task} {claim.sid}: {claim.role} "
                        f"({claim.vendor})") if push else head
        if journal:
            journal({"stage": "elastic", "task": claim.task, "sid": claim.sid,
                     "role": claim.role, "fence": claim.fence, "vendor": claim.vendor,
                     "model": claim.model, "outcome": outcome, "usd": spent,
                     "usd_known": spent is not None, "head": head})
        return {"outcome": outcome, "spent_usd": spent, "branch": branch, "head_sha": head,
                "summary": summary[:500]}
    return fn


# -- lanes: GitHub fan-out --------------------------------------------------
def lanes(plan: TeamPlan) -> list[list[str]]:
    """Sub-tasks joined by a dependency (including two items that touch the
    same file, which ``decompose`` orders) form one lane, so no job waits on
    another job."""
    parent = {s.sid: s.sid for s in plan.subtasks}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for s in plan.subtasks:
        for d in s.depends_on:
            if d in parent:
                parent[find(s.sid)] = find(d)
    groups: dict[str, list[str]] = {}
    for s in plan.subtasks:
        groups.setdefault(find(s.sid), []).append(s.sid)
    return list(groups.values())


def pack(groups: list[list[str]], max_jobs: int) -> list[list[str]]:
    """At most ``max_jobs`` jobs, largest lanes first, each to the lightest job."""
    if max_jobs < 1:
        raise ElasticRefused("no runner slots")
    jobs: list[list[str]] = [[] for _ in range(min(max_jobs, len(groups)))]
    for g in sorted(groups, key=len, reverse=True):
        min(jobs, key=len).extend(g)
    order = {s: i for i, s in enumerate(sid for g in groups for sid in g)}
    return [sorted(j, key=lambda s: order[s]) for j in jobs if j]


def matrix(plan: TeamPlan, max_jobs: int) -> list[dict]:
    return [{"job": i + 1, "sids": ",".join(j)} for i, j in enumerate(pack(lanes(plan), max_jobs))]


def assignments(plan: TeamPlan, max_jobs: int) -> list[dict]:
    """Which sub-tasks each job runs and the most it may spend. The job limits
    are the sub-tasks' own shares, so together they never pass the task budget,
    which was checked against the week before any job starts."""
    share = dict(zip((s.sid for s in plan.subtasks),
                     plan.shares_usd or [plan.per_subtask_usd] * len(plan.subtasks)))
    return [{**j, "usd": round(sum(share[s] for s in j["sids"].split(",")), 4)}
            for j in matrix(plan, max_jobs)]


def plan_record(plan: TeamPlan) -> dict:
    return {"task": plan.task, "agents": plan.agents, "budget_usd": plan.budget_usd,
            "per_subtask_usd": plan.per_subtask_usd, "integration_usd": plan.integration_usd,
            "limited_by": plan.limited_by, "complexity": plan.complexity,
            "roles_total": plan.roles_total, "shares_usd": list(plan.shares_usd),
            "subtasks": [{"sid": s.sid, "title": s.title, "paths": list(s.paths),
                          "depends_on": list(s.depends_on)} for s in plan.subtasks]}


def plan_from_record(rec: dict) -> TeamPlan:
    from .elastic import SubTask
    subs = tuple(SubTask(s["sid"], s["title"], tuple(s["paths"]), tuple(s["depends_on"]))
                 for s in rec["subtasks"])
    return TeamPlan(rec["task"], subs, rec["complexity"], rec["agents"], rec["budget_usd"],
                    rec["per_subtask_usd"], rec["integration_usd"], rec["limited_by"],
                    rec["roles_total"], tuple(float(x) for x in rec.get("shares_usd") or ()))


def only(plan: TeamPlan, sids: list[str]) -> TeamPlan:
    keep = set(sids)
    unknown = keep - {s.sid for s in plan.subtasks}
    if unknown:
        raise ElasticRefused("job names sub-tasks that are not in the plan: "
                             + ", ".join(sorted(unknown)))
    shares = plan.shares_usd or tuple([plan.per_subtask_usd] * len(plan.subtasks))
    pairs = [(s_, c) for s_, c in zip(plan.subtasks, shares) if s_.sid in keep]
    # Each sub-task keeps its own exact share of the task budget.
    return dataclasses.replace(plan, subtasks=tuple(p[0] for p in pairs), shares_usd=tuple(p[1] for p in pairs))


def run_lane(queue: ElasticQueue, plan: TeamPlan, sids: list[str], agent_fn,
             team: list[tuple[str, str]], *, runner: str = "github matrix",
             reserve_usd: float = MIN_AGENT_RESERVE_USD, max_rounds: int = 1000,
             reserve=None, budget=None, offline: bool = False,
             halted: Callable[[], bool] = lambda: False) -> dict:
    """One matrix job: every vendor of ``team`` (``(vendor, model)``) takes
    turns on this job's sub-tasks until each is done, failed or cancelled.
    The queue keeps the independence rules and the budget split. ``budget``
    is the runtime's own, which every paid call is reserved against, and
    ``reserve`` a further gate each claim passes before any paid work (#250
    R2-F1); only an ``offline`` lane runs without a budget. A lane whose next
    lease can't be funded stops: retrying would not change the week.
    ``halted`` says this process was told to shut down (see ``worker_loop``)."""
    sub = only(plan, sids)
    queue.enqueue(sub)
    rounds = 0
    while rounds < max_rounds and not halted():
        rounds += 1
        rows = [r for r in queue.subtasks(plan.task) if r["sid"] in set(sids)]
        if all(r["stage"] not in ROLES for r in rows):
            break
        progressed = False
        for i, (vendor, model) in enumerate(team):
            stats = worker_loop(queue, agent_fn, agent=f"{runner}:{plan.task}:{vendor}:{i}",
                                vendor=vendor, model=model, task=plan.task, runner=runner,
                                reserve_usd=reserve_usd, max_claims=1, idle_exit=True,
                                reserve=reserve, budget=budget, offline=offline, halted=halted)
            progressed = progressed or stats["claims"] > stats["refused"]
            if halted() or queue.store.stopped("global", "elastic", "task:" + plan.task):
                break
        if not progressed or queue.store.stopped("global", "elastic", "task:" + plan.task):
            break
    return {"rounds": rounds, "results": export(queue, plan.task, sids)}


# -- signed hand-off from each job to the merge job -------------------------
def export(queue: ElasticQueue, task: str, sids: list[str] | None = None) -> list[dict]:
    keep = set(sids) if sids is not None else None
    with queue.store._lock:
        touches = [dict(r) for r in queue.store.db.execute(
            "SELECT sid, role, vendor, model FROM elastic_touches WHERE task=? ORDER BY ts", (task,))]
    out = []
    for r in queue.subtasks(task):
        if keep is not None and r["sid"] not in keep:
            continue
        out.append({"sid": r["sid"], "stage": r["stage"], "branch": r["branch"],
                    "head_sha": r["head_sha"], "spent_usd": r["spent_usd"],
                    "unknown_calls": r["unknown_calls"], "unknown_usd": r["unknown_usd"],
                    "spend_known": r["unknown_calls"] == 0,
                    "touches": [[t["role"], t["vendor"], t["model"]] for t in touches if t["sid"] == r["sid"]]})
    return out


def sign_results(secret: bytes, task: str, job: int, results: list[dict], plan: str = "") -> dict:
    """``plan`` is the signature of the plan these results were made under. A
    plan names its own dispatch, so results never pass for another run's."""
    if len(secret) < 32:
        raise ElasticRefused("a signing secret of at least 32 bytes is required")
    body = json.dumps({"task": task, "job": job, "results": results, "plan": plan}, sort_keys=True,
                      separators=(",", ":")).encode()
    return {"body": body.decode(), "mac": hmac.new(secret, RESULT_DOMAIN + body,
                                                   hashlib.sha256).hexdigest()}


def verify_results(secret: bytes, record: dict, task: str, plan: str = "") -> dict:
    body = (record.get("body") or "").encode()
    want = hmac.new(secret, RESULT_DOMAIN + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, record.get("mac") or ""):
        raise ElasticRefused("a job's results are not signed by this runtime")
    data = json.loads(body)
    if data.get("task") != task:
        raise ElasticRefused("a job's results belong to another task")
    if data.get("plan", "") != plan:
        raise ElasticRefused("a job's results belong to another plan or run")
    return data


def check_assignment(assigned: list[dict], job: dict) -> None:
    """A job reports only the sub-tasks the signed plan gave it."""
    mine = [set(a["sids"].split(",")) for a in assigned if a["job"] == job.get("job")]
    if len(mine) != 1:
        raise ElasticRefused(f"job {job.get('job')!r} is not in the plan")
    if not {r.get("sid") for r in job["results"]} <= mine[0]:
        raise ElasticRefused(f"job {job['job']} reports a sub-task it was not given")


def import_results(queue: ElasticQueue, plan: TeamPlan, jobs: list[dict]) -> None:
    """The merge job: rebuild the task's queue from every job's verified
    results. A sub-task reported twice, or not in the plan, is refused. A
    done sub-task whose builder also checked it is refused too."""
    queue.enqueue(plan)
    planned = {s.sid for s in plan.subtasks}
    seen: set[str] = set()
    rows = []
    for job in jobs:
        for r in job["results"]:
            sid = r.get("sid")
            if not isinstance(sid, str) or not _SID.fullmatch(sid) or sid not in planned:
                raise ElasticRefused(f"unknown sub-task in results: {sid!r}")
            if sid in seen:
                raise ElasticRefused(f"sub-task {sid} reported by two jobs")
            seen.add(sid)
            if r.get("stage") not in (*ROLES, DONE, FAILED, "cancelled"):
                raise ElasticRefused(f"bad stage for {sid}")
            try:
                touches = [(role, *identity(v, m)) for role, v, m in r.get("touches") or []]
            except (TypeError, ValueError):
                raise ElasticRefused(f"sub-task {sid} does not say which model did what") from None
            builders = {v for role, v, _ in touches if role == BUILD}
            checkers = [v for role, v, _ in touches if role in CHECK_ROLES]
            if r["stage"] == DONE and not _COMMIT.fullmatch(str(r.get("head_sha") or "")):
                raise ElasticRefused(f"sub-task {sid} names no verified commit")
            roles = {role for role, _, _ in touches}
            if r["stage"] == DONE and (not builders or not set(CHECK_ROLES) <= roles):
                raise ElasticRefused(f"sub-task {sid} was not built and checked in every role")
            if r["stage"] == DONE and (builders & set(checkers) or len(set(checkers)) < len(CHECK_ROLES)):
                raise ElasticRefused(f"sub-task {sid} was not checked by three other vendors")
            rows.append((r, touches))

    def fn(db):
        now = queue.store.clock()
        for r, touches in rows:
            db.execute("UPDATE elastic_subtasks SET stage=?, branch=?, head_sha=?, spent_usd=?,"
                       " unknown_calls=?, unknown_usd=?, updated_at=? WHERE task=? AND sid=?",
                       (r["stage"], r.get("branch"), r.get("head_sha"), float(r["spent_usd"]),
                        int(r["unknown_calls"]), float(r["unknown_usd"]), now, plan.task, r["sid"]))
            for role, vendor, model in touches:
                db.execute("INSERT INTO elastic_touches(task,sid,role,vendor,model,agent,ts)"
                           " VALUES (?,?,?,?,?,?,?)",
                           (plan.task, r["sid"], role, vendor, model, "import", now))
        queue.store._audit(db, plan.task, "elastic", "import_results", jobs=len(jobs),
                           subtasks=len(rows))
    queue.store._tx(fn)


def authors(queue: ElasticQueue, task: str) -> list[str]:
    """Every vendor that built or improved any part of ``task``. None of them
    may review the combined change."""
    with queue.store._lock:
        rows = queue.store.db.execute("SELECT DISTINCT vendor FROM elastic_touches WHERE task=?"
                                      " AND role IN (?,?)", (task, BUILD, REVIEW)).fetchall()
    return sorted(r[0] for r in rows)


def finish(queue: ElasticQueue, plan: TeamPlan, repo_dir: str, base: str, *, push_branch,
           open_pr, journal, git=None) -> dict:
    """Merge every done sub-task into one branch and open one pull request,
    which then goes through the normal review, red team and QA. Anything not
    done, or a conflict, means no PR: the report says why.

    Before the pull request opens, ``journal`` signs who wrote the combined
    commit, which is how Quadrahelm QA knows whom to exclude
    (``qa.elastic_authors``). If that cannot be written, no PR is opened."""
    rows = queue.subtasks(plan.task)
    spent = round(sum(r["spent_usd"] for r in rows), 4)
    unknown = sum(r["unknown_calls"] for r in rows)
    report = {"task": plan.task, "subtasks": len(rows),
              "done": sum(1 for r in rows if r["stage"] == DONE),
              "spent_known_usd": spent, "unknown_charges": unknown,
              # unknown is shown as unknown, never as zero
              "spent_worst_case_usd": round(spent + sum(r["unknown_usd"] for r in rows), 4)}
    into = integration_branch(plan.task)
    out = merge_back(queue, plan.task, repo_dir, base, into, git=git)
    if out is None:
        report["pr"] = None
        report["why"] = "not every sub-task is done (failed, cancelled or still open)"
        return report
    report.update(merged=out.merged, conflicts=out.conflicts, missing=out.missing)
    if not out.clean:
        report["pr"] = None
        report["why"] = "merge-back conflict: those sub-tasks go back to be rebuilt"
        return report
    head = push_branch(into)
    if not _COMMIT.fullmatch(str(head)):
        raise ElasticRefused("the combined branch has no commit to sign")
    journal({"stage": "elastic", "action": COMBINED, "branch": into, "head": head,
             "authors": authors(queue, plan.task)})
    report["pr"] = open_pr(into, head, report)
    return report
