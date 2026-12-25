"""Command-line wiring for real elastic runs (``python -m runtime elastic
fanout|lane|merge|enqueue|worker``). Off until ``LEDGERSLAB_ELASTIC=on``.

Every paid command first does what the existing paid runtime does: it checks
the stop switches, ``LEDGERSLAB_PAID_CALLS=enabled``, the dedicated GitHub App
installation, the branch rules on ``main`` (a person approves the latest push,
stale approvals dismissed, required checks, no bypass) and the task itself
(open, trusted author, no label that waits for a person, unchanged since it was
planned). Models come from ``LEDGERSLAB_WORKFORCE_MODELS`` or
``LEDGERSLAB_PILOT_MODELS`` through the capped OpenRouter key; the weekly cap
in ``LEDGERSLAB_PILOT_BUDGET`` and each sub-task's share of the task budget are
enforced on every call and never raised.
"""
from __future__ import annotations

import copy
import dataclasses
import glob
import json
import os
import re
import signal
import sys
import time

from .elastic_db import open_queue, open_store
from .elastic import (BUILD, DONE, MIN_AGENT_RESERVE_USD, ROLES, Cancelled, ElasticQueue, GithubMatrixRunner,
                      WorkerPoolRunner, size_team, worker_loop)
from .elastic_run import (ElasticRefused, RepositoryStopped, assignments, check_assignment, check_budget,
                          check_issue, finish, import_results, make_agent_fn, plan_from_record, plan_record, require_enabled,
                          run_lane, sign_results, verify_results)
from .providers import ProviderError
from .store import Store

PLAN_DOMAIN_JOB = 0  # the planning record is signed as "job 0"
MIN_VENDORS = 4


def _out(data: dict, path: str | None = None) -> None:
    text = json.dumps(data, indent=2, sort_keys=True)
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    print(text)


@dataclasses.dataclass
class Context:
    gh: object
    project: object
    login: str
    secret: bytes
    authors: set
    policy: object


def setup(env=os.environ, *, paid: bool = True) -> Context:
    """The existing paid runtime's checks, in the same order."""
    require_enabled(env)
    if paid and env.get("LEDGERSLAB_PAID_CALLS") != "enabled":
        raise ElasticRefused("paid calls are disabled (LEDGERSLAB_PAID_CALLS)")
    from .budget import BudgetPolicy
    from .github_app import GitHubApp, select_installation, write_client
    from .live_pilot import STAGING, ensure_staging
    from .pilot_gates import verify_github_gates, verify_pilot_installation
    from .projects import dispatch_project
    from .qa_repos import LEDGERSLAB_REPOS
    project = dispatch_project("ledgerslab")
    if project.repository.lower() not in LEDGERSLAB_REPOS:
        raise ElasticRefused("elastic runs are restricted to Ledger's Lab")
    policy = BudgetPolicy.from_env(env)
    if not policy or not policy.weekly_cap:
        raise ElasticRefused("a weekly budget (LEDGERSLAB_PILOT_BUDGET) is required")
    raw = env.get("LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS", "")
    if not re.fullmatch(r"[1-9][0-9]*(?:,[1-9][0-9]*)*", raw):
        raise ElasticRefused("configure explicit trusted issue author IDs")
    secret = env.get("LEDGERSLAB_PILOT_HANDOVER_KEY", "").encode()
    if len(secret) < 32:
        raise ElasticRefused("configure the pilot handover signing secret")
    app = GitHubApp(env.get("LEDGERSLAB_PILOT_APP_ID", ""), env.get("LEDGERSLAB_PILOT_APP_PRIVATE_KEY", ""))
    installation = select_installation(app, env.get("LEDGERSLAB_PILOT_INSTALLATION_ID", ""))
    verify_pilot_installation(app, installation, project.repository)
    gh = write_client(app, installation, project.repository)
    verify_github_gates(gh, project, per_run_approval=False)   # main keeps its human gate
    gh.merge_base = STAGING
    ensure_staging(gh, project.base_branch)
    project = dataclasses.replace(project, base_branch=STAGING)
    return Context(gh, project, app.app()["slug"] + "[bot]", secret,
                   {int(v) for v in raw.split(",")}, policy)


def _check_stop(ctx: Context) -> None:
    from .caliber import open_flag
    if open_flag(ctx.gh, "team:stop"):
        raise RepositoryStopped("a team:stop issue is open")


def _issue(ctx: Context, number: int, digest: str | None = None) -> dict:
    """The issue as it is now, if it may be worked on. ``digest`` is the text
    it was planned from: a changed issue is refused until it is planned again."""
    from .handover import task_digest
    _check_stop(ctx)
    issue = ctx.gh.get(f"{ctx.gh.base}/issues/{number}")
    check_issue(issue, ctx.authors)
    if digest is not None and task_digest(ctx.gh.repo, issue) != digest:
        raise ElasticRefused("the task changed after it was planned: plan it again")
    return issue


def _live(ctx: Context, number: int, digest: str):
    """What people decided on GitHub since the work began, read afresh: an
    open ``team:stop`` before every model call, and before a push also a task
    that was held, closed or changed. If it can't be read, the work stops."""
    def live(pushing: bool) -> None:
        try:
            if pushing:
                _issue(ctx, number, digest)
            else:
                _check_stop(ctx)
        except ElasticRefused as exc:
            raise Cancelled(str(exc)) from None
        except Exception as exc:
            raise Cancelled(f"the stop switch could not be read ({type(exc).__name__})") from None
    return live


def _task_ceiling(ctx: Context, budget) -> float | None:
    """The administrator's lowest per-task limit, from the runtime budget and
    the Tower's controls, or None. Both are kept per task key, and every elastic
    claim has its own key, so here the limit is applied to the task as a whole."""
    found = [ctx.policy.per_task_usd]
    if budget.control is not None:
        found.append(budget.control.state()[1]["limits"]["per_task_usd"])
    found = [v for v in found if v is not None]
    return min(found) if found else None


def _check_ceiling(budget_usd: float, ceiling: float | None) -> None:
    if ceiling is not None and budget_usd > ceiling + 1e-9:
        raise ElasticRefused(f"the task was planned with ${budget_usd}, more than the "
                             f"administrator's limit of ${ceiling} for one task: plan it again")


def _weekly_gate(ctx: Context, store: Store, env=os.environ, *, live):
    """The shared gate a claim passes before any paid work (#250 R2-F1): the
    task may still be worked on (``live``), paid calls are on, no stop applies, and the week still has the
    claim's whole allowance. Read afresh for every claim; each call is then
    also refused by the claim's own provider budget before it is made."""
    from .budget import Budget
    from .pilot_spend import pilot_providers

    def gate(claim) -> bool:
        budget = Budget(store, ctx.policy, prices={}, env=env)
        if not budget.enabled or budget.env_stop:
            return False
        try:
            live(True)
        except Cancelled:
            return False
        try:
            loaded = pilot_providers(env, budget, workforce=True)
            return bool(loaded) and claim.reserve_usd <= loaded[0].verify_cap() + 1e-9
        except Exception:
            # What is left of the week can't be read, so nothing is spent. The
            # lease is already issued: a "no" gives it back unused.
            return False
    return gate


def _tower_room(ctx: Context, budget, weekly_left: float) -> float:
    """The week's remainder, lowered to what the Tower's overall budgets leave.
    Each job starts with its own empty spend records, so the Tower's limits are
    applied here, once, to the whole run. Everything the key has used this week
    counts against each of them, which can only understate what is left."""
    if budget.control is None:
        return weekly_left
    state = budget.control.state()[1]
    if not state.get("alerts", {}).get("hard_stop", True):
        return weekly_left
    used = max(0.0, (ctx.policy.key_cap or 0.0) - weekly_left)
    limits = (state.get("budgets", {}).get("overall") or {}).values()
    return max(0.0, round(min([weekly_left, *(limit - used for limit in limits)]), 4))


def _providers(ctx: Context, store: Store, reserve_usd: float, env=os.environ, *,
               job_usd: float | None = None):
    """``(providers, team, weekly remainder, the administrator's task limit,
    the runtime's budget)``.

    Every claim gets its own provider, whose budget refuses, before the call,
    any request that could take that claim past its own allowance. ``job_usd``
    is one matrix job's signed part of the week: jobs can't see each other's
    spend records, so none may spend more than the part set aside for it."""
    from .budget import Budget
    from .pilot_spend import pilot_providers
    budget = Budget(store, ctx.policy, prices={}, env=env)
    loaded = pilot_providers(env, budget, workforce=True)
    by_vendor = {p.model.split("/", 1)[0]: p for p in loaded}
    weekly_left = _tower_room(ctx, budget, round(loaded[0].verify_cap(), 4))
    policy = ctx.policy
    if job_usd is not None:
        if not 0 < job_usd <= policy.weekly_cap:
            raise ElasticRefused("this job's part of the week is not an amount within it")
        # The key was checked above against the whole weekly limit.
        policy = dataclasses.replace(policy, weekly_usd=job_usd, agents_weekly_usd=None)
        budget.policy = policy
    team = [(v, p.model) for v, p in by_vendor.items()]
    if len(team) < MIN_VENDORS:
        # A builder never checks its own work and no vendor checks a sub-task
        # twice, so review, red team and verify need three vendors besides it.
        raise ElasticRefused(f"elastic runs need {MIN_VENDORS} vendors "
                             "(set LEDGERSLAB_WORKFORCE_MODELS); found " + str(len(team)))

    def providers(vendor, model, task_key, cap_usd):
        p = by_vendor.get(vendor)
        if p is None or p.model != model:
            raise ElasticRefused(f"{vendor} is not a configured model")
        if not 0 < cap_usd <= reserve_usd:
            raise ElasticRefused("a claim may not spend more than its allowance")
        limits = [v for v in (cap_usd, policy.per_task_usd) if v is not None]
        mine = copy.copy(p)
        mine.budget = Budget(store, dataclasses.replace(policy, per_task_usd=min(limits)),
                             prices=budget.prices, enabled=budget.enabled, env=env,
                             control=budget.control)
        return mine
    return providers, team, weekly_left, _task_ceiling(ctx, budget), budget


def detach(ws, sha: str) -> None:
    """Put a checkout on exactly ``sha``, whatever its branch points at now."""
    if not re.fullmatch(r"[0-9a-f]{40}", str(sha or "")):
        raise ElasticRefused("there is no recorded commit to check")
    ws._git("fetch", "-q", "--depth", "50", "origin", sha, auth=True)
    ws._git("checkout", "-q", "--detach", sha)
    if ws.head() != sha:
        raise ElasticRefused("the checkout is not at the recorded commit")


def start_build(ws, prerequisites: list[str], rebuild_base: str | None = None) -> None:
    """Put a build's checkout on what it builds on: the base, or the commit a
    conflict is rebuilt from, with the exact verified commit of every sub-task
    it depends on merged in."""
    if rebuild_base:
        detach(ws, rebuild_base)
    for sha in prerequisites:
        if not re.fullmatch(r"[0-9a-f]{40}", str(sha or "")):
            raise ElasticRefused("a prerequisite has no verified commit")
        ws._git("fetch", "-q", "--depth", "50", "origin", sha, auth=True)
        ws._git("merge", "-q", "--no-edit", sha)


def _prerequisites(queue: ElasticQueue, row: dict) -> list[str]:
    rows = {r["sid"]: r for r in queue.subtasks(row["task"])}
    needs = [rows[d] for d in json.loads(row["depends_on"])]
    if any(r["stage"] != DONE for r in needs):
        raise ElasticRefused("a prerequisite is not done")
    return [r["head_sha"] for r in needs]


def _agent_fn(ctx: Context, queue: ElasticQueue, issue: dict, providers, env=os.environ,
              max_steps: int = 30, *, live):
    from .agent import Agent
    from .handover import Journal, task_digest
    from .workspace import Workspace, default_test_command, is_safeguard
    url = f"https://github.com/{ctx.project.repository}.git"
    journal = Journal(ctx.gh, issue["number"], task_digest(ctx.gh.repo, issue), ctx.login,
                           ctx.secret, task=issue)

    def workspace(claim, row):
        branch = ctx.project.base_branch if claim.role == BUILD else row["branch"]
        ws = Workspace.clone(url, branch, ctx.gh.git_auth_header(), ctx.gh.secret_values())
        try:
            if claim.role == BUILD:
                start_build(ws, _prerequisites(queue, row), queue.rebuild_base(claim))
            else:
                detach(ws, row["head_sha"])
        except BaseException:
            ws.remove()
            raise
        ws.test_image = env.get("LEDGERSLAB_TEST_IMAGE") or ctx.project.test_image
        ws.governance = is_safeguard       # agents never change the runtime's safeguards
        return ws

    def run_agent(provider, ws, mode, text, task_key):
        test = ctx.project.test_command or default_test_command(ws.root)
        return Agent(provider, ws, test, max_steps=max_steps, task_key=task_key).run(mode, text)

    def push(ws, branch, message):
        return ws.commit_and_push(branch, message, force=True)
    return make_agent_fn(queue, issue, providers=providers, workspace=workspace,
                         run_agent=run_agent, push=push, journal=journal.write, live=live)


def _reserve(plan) -> float:
    """Each claim's allowance: the sub-task's share split over its four roles.
    A rebuild after a rejection must fit in what is left, or it waits."""
    return max(MIN_AGENT_RESERVE_USD, round(plan.per_subtask_usd / len(ROLES), 4))


def _dispatch(env) -> tuple[str, str]:
    """This workflow run and which attempt at it this is."""
    run, attempt = env.get("GITHUB_RUN_ID", ""), env.get("GITHUB_RUN_ATTEMPT", "")
    if not run.isdigit() or not attempt.isdigit():
        raise ElasticRefused("a fan-out runs only as a GitHub workflow run")
    return run, attempt


@dataclasses.dataclass
class SignedPlan:
    plan: object
    digest: str          # the issue text it was made from
    number: int
    run: str
    attempt: str
    jobs: list           # elastic_run.assignments
    mac: str             # names this plan in every job's signed results


def _signed_plan(ctx: Context, path: str, env=os.environ) -> SignedPlan:
    run, _ = _dispatch(env)
    with open(path, encoding="utf-8") as f:
        signed = json.load(f)["plan"]
    task = json.loads(signed["body"])["task"]
    data = verify_results(ctx.secret, signed, task)
    rec = data["results"][0]
    if rec["run"] != run:
        raise ElasticRefused("the plan belongs to another workflow run")
    return SignedPlan(plan_from_record(rec["plan"]), rec["digest"], int(task.split("#", 1)[1]),
                      rec["run"], rec["attempt"], rec["jobs"], signed["mac"])


def fanout(args, env=os.environ) -> int:
    from .handover import task_digest
    run, attempt = _dispatch(env)
    ctx = setup(env)
    issue = _issue(ctx, args.issue)
    store = Store()
    _, _, weekly_left, ceiling, _ = _providers(ctx, store, MIN_AGENT_RESERVE_USD, env)
    runner = GithubMatrixRunner.from_env(env)
    plan = size_team(issue, task_key=f"issue#{issue['number']}", slots=runner.max_jobs,
                     weekly_remaining_usd=weekly_left, ceiling_usd=ceiling)
    check_budget(plan, weekly_left)
    jobs = assignments(plan, runner.max_jobs)
    rec = {"plan": plan_record(plan), "digest": task_digest(ctx.gh.repo, issue),
           "run": run, "attempt": attempt, "jobs": jobs}
    signed = sign_results(ctx.secret, plan.task, PLAN_DOMAIN_JOB, [rec])
    _out({"plan": signed, "matrix": [{"job": j["job"], "sids": j["sids"]} for j in jobs], "agents": plan.agents,
          "limited_by": plan.limited_by, "budget_usd": plan.budget_usd,
          "weekly_remaining_usd": weekly_left}, args.out)
    return 0


class Shutdown:
    """SIGTERM asks this one process to end. The handler only sets a flag: it
    can run in the middle of a database call, where a second one could hang or
    be rolled back with the first. Nothing is stored, so the same worker started
    again works; stopping a worker for good is what the stop switches are for."""

    def __init__(self):
        self.asked = False
        signal.signal(signal.SIGTERM, self._ask)

    def _ask(self, *_):
        self.asked = True

    def __call__(self) -> bool:
        return self.asked

    def wait(self, seconds: float) -> None:
        """Sleep, but notice a shutdown within a second."""
        until = time.monotonic() + seconds
        while not self.asked and (left := until - time.monotonic()) > 0:
            time.sleep(min(1.0, left))


def lane(args, env=os.environ) -> int:
    ctx = setup(env)
    signed = _signed_plan(ctx, args.plan, env)
    plan = signed.plan
    if _dispatch(env)[1] != signed.attempt:
        # A job run again starts with empty spend records, so it could spend its
        # part of the week twice. Running the whole workflow again plans afresh.
        raise ElasticRefused("this job was started again under an old plan: run all jobs again")
    job = next((j for j in signed.jobs if j["job"] == args.job), None)
    if job is None or args.sids != job["sids"]:
        raise ElasticRefused("the plan gives this job other sub-tasks")
    issue = _issue(ctx, signed.number, signed.digest)
    live = _live(ctx, signed.number, signed.digest)
    store = Store(args.state)
    reserve = _reserve(plan)
    providers, team, _, ceiling, budget = _providers(ctx, store, reserve, env, job_usd=job["usd"])
    _check_ceiling(plan.budget_usd, ceiling)
    queue = ElasticQueue(store, models=[model for _, model in team])
    fn = _agent_fn(ctx, queue, issue, providers, env, live=live)
    sids = [s for s in args.sids.split(",") if s]
    report = run_lane(queue, plan, sids, fn, team, budget=budget, reserve_usd=reserve,
                      reserve=_weekly_gate(ctx, store, env, live=live), halted=Shutdown())
    _out({"signed": sign_results(ctx.secret, plan.task, args.job, report["results"], signed.mac),
          "rounds": report["rounds"]}, args.out)
    return 0


def merge(args, env=os.environ) -> int:
    import tempfile
    from .handover import Journal
    from .workspace import Workspace
    ctx = setup(env)
    signed = _signed_plan(ctx, args.plan, env)
    plan, digest, number = signed.plan, signed.digest, signed.number
    issue = _issue(ctx, number, digest)
    journal = Journal(ctx.gh, number, digest, ctx.login, ctx.secret, task=issue)
    jobs = []
    for path in sorted(glob.glob(os.path.join(args.results, "**", "*.json"), recursive=True)):
        with open(path, encoding="utf-8") as f:
            jobs.append(verify_results(ctx.secret, json.load(f)["signed"], plan.task, signed.mac))
        check_assignment(signed.jobs, jobs[-1])
    queue = ElasticQueue(Store())
    import_results(queue, plan, jobs)
    url = f"https://github.com/{ctx.project.repository}.git"
    ws = Workspace.clone(url, ctx.project.base_branch, ctx.gh.git_auth_header(),
                         ctx.gh.secret_values(), parent=tempfile.gettempdir())

    def push_branch(branch):
        _issue(ctx, number, digest)         # a stop since the job began
        ws._git("push", "-q", "--force", "origin", f"{branch}:refs/heads/{branch}", auth=True)
        return ws._git("rev-parse", branch).strip()

    def open_pr(branch, head, report):
        _issue(ctx, number, digest)
        pr = ctx.gh.write("POST", "/pulls", {
            "title": f"Elastic: #{number} ({report['done']} parts by independent agents)"[:200],
            "head": branch, "base": ctx.project.base_branch,
            "body": (f"For #{number}. {report['done']} sub-tasks were each built, reviewed, "
                     "red-teamed and verified by different vendors, then merged here. This pull "
                     "request now goes through the normal review, red team and Quadrahelm QA. "
                     f"Known spend ${report['spent_known_usd']}; unknown charges: "
                     f"{report['unknown_charges']}. Production (`main`) only changes when a "
                     "maintainer merges the promotion PR.")})
        return pr.get("number")
    try:
        for row in queue.subtasks(plan.task):
            if row["branch"]:
                ws._git("fetch", "-q", "origin", f"+refs/heads/{row['branch']}:refs/heads/{row['branch']}",
                        auth=True)
        report = finish(queue, plan, str(ws.root), ctx.project.base_branch, push_branch=push_branch,
                        open_pr=open_pr, journal=journal.write)
    finally:
        ws.remove()
    _out(report, args.out)
    return 0 if report.get("pr") else 1


def enqueue(args, env=os.environ) -> int:
    """Worker pool: plan a task into the shared state file."""
    from .handover import task_digest
    ctx = setup(env)
    if WorkerPoolRunner.from_env(env) is None:
        raise ElasticRefused("no worker pool is configured (LEDGERSLAB_WORKER_POOL)")
    issue = _issue(ctx, args.issue)
    store = Store(args.state)
    _, _, weekly_left, ceiling, _ = _providers(ctx, store, MIN_AGENT_RESERVE_USD, env)
    pool = WorkerPoolRunner.from_env(env)
    plan = size_team(issue, task_key=f"issue#{issue['number']}", slots=pool.max_workers,
                     weekly_remaining_usd=weekly_left, ceiling_usd=ceiling)
    check_budget(plan, weekly_left)
    queue = open_queue(store, weekly_cap_usd=ctx.policy.weekly_cap, env=env)
    try:
        added = queue.enqueue(plan, task_digest(ctx.gh.repo, issue))
    except ValueError as exc:
        raise ElasticRefused(str(exc)) from None
    finally:
        _close_shared(queue, store)
    _out({"task": plan.task, "added": added, "agents": plan.agents, "limited_by": plan.limited_by})
    return 0


def _close_shared(queue, store) -> None:
    """The shared database's connection is closed when the command ends (#252 N2)."""
    if queue.store is not store and hasattr(queue.store, "close"):
        queue.store.close()


def worker(args, env=os.environ) -> int:
    """Worker pool: one long-lived worker for one vendor. Run many of these
    (for example Render background workers) against one shared state file."""
    ctx = setup(env)
    if WorkerPoolRunner.from_env(env) is None:
        raise ElasticRefused("no worker pool is configured (LEDGERSLAB_WORKER_POOL)")
    store = Store(args.state)          # this machine's own spend records
    # The queue, its stop switches and the weekly ledger: shared by every
    # machine when LEDGERSLAB_ELASTIC_DB_URL is set, else the same local file.
    queue = open_queue(store, weekly_cap_usd=ctx.policy.weekly_cap, env=env)
    shared = queue.store
    try:
        halted = Shutdown()
        stats_total: dict = {}
        refused: dict = {}
        while not halted() and not shared.stopped("global", "elastic", "peer:" + args.agent):
            worked = False
            for task in [args.task] if args.task else _open_tasks(queue):
                if halted():
                    break
                try:
                    issue, live = _pool_issue(ctx, queue, task)
                except RepositoryStopped:
                    raise                                    # everything stops, not one task
                except ElasticRefused as exc:
                    if args.task:
                        raise
                    _skip(queue, args.agent, task, str(exc), refused)
                    continue
                plan_rows = queue.subtasks(task)
                reserve = max(MIN_AGENT_RESERVE_USD,
                              round(min(r["budget_usd"] for r in plan_rows) / len(ROLES), 4))
                try:
                    providers, team, _, ceiling, budget = _providers(ctx, store, reserve, env)
                except ProviderError as exc:         # the key or its week can't be used now: wait, lease nothing
                    _skip(queue, args.agent, task, str(exc), refused)
                    continue
                try:
                    _check_ceiling(queue.budget_usd(task), ceiling)
                except ElasticRefused as exc:
                    if args.task:
                        raise
                    _skip(queue, args.agent, task, str(exc), refused)
                    continue
                refused.pop(task, None)
                queue.configure(m for _, m in team)       # the same queue: shared, if it is shared
                model = dict(team).get(args.vendor)
                if model is None:
                    raise ElasticRefused(f"{args.vendor} is not a configured vendor")
                fn = _agent_fn(ctx, queue, issue, providers, env, live=live)
                stats = worker_loop(queue, fn, budget=budget, agent=args.agent, vendor=args.vendor, model=model,
                                    task=task, runner=f"worker pool ({env.get('LEDGERSLAB_WORKER_POOL')})",
                                    reserve_usd=reserve, idle_exit=True,
                                    reserve=_weekly_gate(ctx, store, env, live=live), halted=halted)
                for k, v in stats.items():
                    stats_total[k] = stats_total.get(k, 0) + v
                if stats["claims"] > stats["refused"]:
                    worked = True
                    break                                    # the oldest task first again
            if args.once:
                break
            if not worked:
                halted.wait(args.poll)      # nothing this vendor may do or afford yet
        _out({"agent": args.agent, "vendor": args.vendor, "skipped": refused, **stats_total})
        return 0
    finally:
        _close_shared(queue, store)


def _pool_issue(ctx: Context, queue: ElasticQueue, task: str) -> tuple:
    """The issue behind a queued task and its live checks, if its plan still
    stands: the queue holds the sub-tasks and budget of the text it was planned
    from, so a changed issue waits until it is planned again."""
    digest, number = queue.issue_digest(task), int(task.split("#", 1)[1])
    if digest is None:
        raise ElasticRefused("the task was queued without its issue's text: plan it again")
    return _issue(ctx, number, digest), _live(ctx, number, digest)


def _skip(queue: ElasticQueue, agent: str, task: str, reason: str, refused: dict) -> None:
    """Leave one task for a person and go on with the next; said once per reason."""
    if refused.get(task) != reason:
        refused[task] = reason
        queue.store._tx(lambda db: queue.store._audit(db, task, agent, "elastic_skip", reason=reason[:200]))


def _open_tasks(queue: ElasticQueue) -> list[str]:
    """Every task that can still move without a person, oldest first."""
    with queue.store._lock:
        rows = queue.store.db.execute("SELECT task FROM elastic_tasks ORDER BY created_at, task").fetchall()
    return [r[0] for r in rows if not queue.finished(r[0])]


_SCOPE = re.compile(r"elastic|(peer|vendor):\S+")


def switch(args, env=os.environ) -> int:
    """Set or lift a stop switch where the workers read it: the shared database,
    if there is one. Always available: stopping work must not depend on any gate."""
    if not _SCOPE.fullmatch(args.scope):
        raise ElasticRefused("the scope is elastic, peer:<agent> or vendor:<vendor>")
    local = Store(args.state)
    shared = open_store(local, env)
    try:
        if args.elastic_cmd == "stop":
            shared.stop(args.scope, args.reason)
        else:
            shared.resume(args.scope)
    finally:
        if shared is not local:
            shared.close()
    _out({"stopped" if args.elastic_cmd == "stop" else "resumed": args.scope, "shared": shared is not local})
    return 0


COMMANDS = {"fanout": fanout, "lane": lane, "merge": merge, "enqueue": enqueue, "worker": worker,
            "stop": switch, "resume": switch}


def cli(args) -> int:
    try:
        return COMMANDS[args.elastic_cmd](args)
    except ElasticRefused as exc:
        _out({"refused": str(exc), "model_calls": 0})
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(2)
