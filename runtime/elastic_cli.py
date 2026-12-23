"""Command-line wiring for real elastic runs (``python -m runtime elastic
fanout|lane|merge|enqueue|worker``). Off until ``LEDGERSLAB_ELASTIC=on``.

Every paid command first does what the existing paid runtime does: it checks
the stop switches, ``LEDGERSLAB_PAID_CALLS=enabled``, the dedicated GitHub App
installation, the branch rules on ``main`` (a person approves the latest push,
stale approvals dismissed, required checks, no bypass) and the task itself
(open, trusted author, not held, not ``needs-human``, unchanged since it was
planned). Models come from ``LEDGERSLAB_WORKFORCE_MODELS`` or
``LEDGERSLAB_PILOT_MODELS`` through the capped OpenRouter key; the weekly cap
in ``LEDGERSLAB_PILOT_BUDGET`` and each sub-task's share of the task budget are
enforced on every call and never raised.
"""
from __future__ import annotations

import dataclasses
import glob
import json
import os
import re
import signal
import sys

from .elastic_db import open_queue
from .elastic import (BUILD, MIN_AGENT_RESERVE_USD, ROLES, ElasticQueue, GithubMatrixRunner,
                      WorkerPoolRunner, size_team, worker_loop)
from .elastic_run import (ElasticRefused, check_budget, check_issue, finish, import_results,
                          make_agent_fn, matrix, plan_from_record, plan_record, require_enabled,
                          run_lane, sign_results, verify_results)
from .store import Store

PLAN_DOMAIN_JOB = 0
MIN_VENDORS = 4  # the planning record is signed as "job 0"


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
    project = dispatch_project("ledgerslab")
    if project.repository.lower() != "aj78607860/ledgerslab":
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


def _issue(ctx: Context, number: int) -> dict:
    from .caliber import open_flag
    if open_flag(ctx.gh, "team:stop"):
        raise ElasticRefused("a team:stop issue is open")
    issue = ctx.gh.get(f"{ctx.gh.base}/issues/{number}")
    check_issue(issue, ctx.authors)
    return issue


def _providers(ctx: Context, store: Store, reserve_usd: float, env=os.environ):
    """One budget per process: each claim has its own task key, and the
    per-task limit is the claim's allowance, so no claim can spend more."""
    from .budget import Budget
    from .pilot_spend import pilot_providers
    policy = dataclasses.replace(ctx.policy, per_task_usd=reserve_usd)
    budget = Budget(store, policy, prices={})
    loaded = pilot_providers(env, budget, workforce=True)
    by_vendor = {p.model.split("/", 1)[0]: p for p in loaded}
    weekly_left = round(loaded[0].verify_cap(), 4)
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
        if cap_usd > reserve_usd:
            raise ElasticRefused("a claim may not spend more than its allowance")
        return p
    return providers, team, weekly_left


def _agent_fn(ctx: Context, queue: ElasticQueue, issue: dict, providers, env=os.environ,
              max_steps: int = 30):
    from .agent import Agent
    from .handover import Journal, task_digest
    from .workspace import Workspace, default_test_command, is_safeguard
    url = f"https://github.com/{ctx.project.repository}.git"
    journal = Journal(ctx.gh, issue["number"], task_digest(ctx.gh.repo, issue), ctx.login,
                           ctx.secret, task=issue)

    def workspace(claim, row):
        branch = ctx.project.base_branch if claim.role == BUILD else row["branch"]
        ws = Workspace.clone(url, branch, ctx.gh.git_auth_header(), ctx.gh.secret_values())
        ws.test_image = env.get("LEDGERSLAB_TEST_IMAGE") or ctx.project.test_image
        ws.governance = is_safeguard       # agents never change the runtime's safeguards
        return ws

    def run_agent(provider, ws, mode, text, task_key):
        test = ctx.project.test_command or default_test_command(ws.root)
        return Agent(provider, ws, test, max_steps=max_steps, task_key=task_key).run(mode, text)

    def push(ws, branch, message):
        return ws.commit_and_push(branch, message, force=True)
    return make_agent_fn(queue, issue, providers=providers, workspace=workspace,
                         run_agent=run_agent, push=push, journal=journal.write)


def _reserve(plan) -> float:
    """Each claim's allowance: the sub-task's share split over its four roles.
    A rebuild after a rejection must fit in what is left, or it waits."""
    return max(MIN_AGENT_RESERVE_USD, round(plan.per_subtask_usd / len(ROLES), 4))


def _signed_plan(ctx: Context, path: str) -> tuple:
    with open(path, encoding="utf-8") as f:
        signed = json.load(f)["plan"]
    task = json.loads(signed["body"])["task"]
    data = verify_results(ctx.secret, signed, task)
    rec = data["results"][0]
    return plan_from_record(rec["plan"]), rec["digest"], int(task.split("#", 1)[1])


def fanout(args, env=os.environ) -> int:
    from .handover import task_digest
    ctx = setup(env)
    issue = _issue(ctx, args.issue)
    store = Store()
    _, _, weekly_left = _providers(ctx, store, MIN_AGENT_RESERVE_USD, env)
    runner = GithubMatrixRunner.from_env(env)
    plan = size_team(issue, task_key=f"issue#{issue['number']}", slots=runner.max_jobs,
                     weekly_remaining_usd=weekly_left)
    check_budget(plan, weekly_left)
    rec = {"plan": plan_record(plan), "digest": task_digest(ctx.gh.repo, issue)}
    signed = sign_results(ctx.secret, plan.task, PLAN_DOMAIN_JOB, [rec])
    _out({"plan": signed, "matrix": matrix(plan, runner.max_jobs), "agents": plan.agents,
          "limited_by": plan.limited_by, "budget_usd": plan.budget_usd,
          "weekly_remaining_usd": weekly_left}, args.out)
    return 0


def lane(args, env=os.environ) -> int:
    from .handover import task_digest
    ctx = setup(env)
    plan, digest, number = _signed_plan(ctx, args.plan)
    issue = _issue(ctx, number)
    if task_digest(ctx.gh.repo, issue) != digest:
        raise ElasticRefused("the task changed after it was planned: plan it again")
    store = Store(args.state)
    queue = ElasticQueue(store)
    reserve = _reserve(plan)
    providers, team, _ = _providers(ctx, store, reserve, env)
    fn = _agent_fn(ctx, queue, issue, providers, env)
    sids = [s for s in args.sids.split(",") if s]

    def stopped(*_):
        store.stop("elastic", "SIGTERM", "runner")
    signal.signal(signal.SIGTERM, stopped)
    report = run_lane(queue, plan, sids, fn, team)
    _out({"signed": sign_results(ctx.secret, plan.task, args.job, report["results"]),
          "rounds": report["rounds"]}, args.out)
    return 0


def merge(args, env=os.environ) -> int:
    import tempfile
    from .workspace import Workspace
    ctx = setup(env)
    plan, _, number = _signed_plan(ctx, args.plan)
    _issue(ctx, number)
    jobs = []
    for path in sorted(glob.glob(os.path.join(args.results, "**", "*.json"), recursive=True)):
        with open(path, encoding="utf-8") as f:
            jobs.append(verify_results(ctx.secret, json.load(f)["signed"], plan.task))
    queue = ElasticQueue(Store())
    import_results(queue, plan, jobs)
    url = f"https://github.com/{ctx.project.repository}.git"
    ws = Workspace.clone(url, ctx.project.base_branch, ctx.gh.git_auth_header(),
                         ctx.gh.secret_values(), parent=tempfile.gettempdir())
    for row in queue.subtasks(plan.task):
        if row["branch"]:
            ws._git("fetch", "-q", "origin", f"+refs/heads/{row['branch']}:refs/heads/{row['branch']}",
                    auth=True)

    def push_branch(branch):
        ws._git("push", "-q", "--force", "origin", f"{branch}:refs/heads/{branch}", auth=True)
        return ws._git("rev-parse", branch).strip()

    def open_pr(branch, head, report):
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
    report = finish(queue, plan, str(ws.root), ctx.project.base_branch, push_branch=push_branch,
                    open_pr=open_pr)
    _out(report, args.out)
    return 0 if report.get("pr") else 1


def enqueue(args, env=os.environ) -> int:
    """Worker pool: plan a task into the shared state file."""
    ctx = setup(env)
    if WorkerPoolRunner.from_env(env) is None:
        raise ElasticRefused("no worker pool is configured (LEDGERSLAB_WORKER_POOL)")
    issue = _issue(ctx, args.issue)
    store = Store(args.state)
    _, _, weekly_left = _providers(ctx, store, MIN_AGENT_RESERVE_USD, env)
    pool = WorkerPoolRunner.from_env(env)
    plan = size_team(issue, task_key=f"issue#{issue['number']}", slots=pool.max_workers,
                     weekly_remaining_usd=weekly_left)
    check_budget(plan, weekly_left)
    added = open_queue(store, weekly_cap_usd=ctx.policy.weekly_cap, env=env).enqueue(plan)
    _out({"task": plan.task, "added": added, "agents": plan.agents, "limited_by": plan.limited_by})
    return 0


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

    def stopped(*_):
        shared.stop("peer:" + args.agent, "SIGTERM", "runner")
    signal.signal(signal.SIGTERM, stopped)
    stats_total: dict = {}
    while not shared.stopped("global", "elastic", "peer:" + args.agent):
        task = args.task or _next_task(queue)
        if task is None:
            if args.once:
                break
            import time
            time.sleep(args.poll)
            continue
        number = int(task.split("#", 1)[1])
        issue = _issue(ctx, number)
        plan_rows = queue.subtasks(task)
        reserve = max(MIN_AGENT_RESERVE_USD,
                      round(min(r["budget_usd"] for r in plan_rows) / len(ROLES), 4))
        providers, team, _ = _providers(ctx, store, reserve, env)
        model = dict(team).get(args.vendor)
        if model is None:
            raise ElasticRefused(f"{args.vendor} is not a configured vendor")
        fn = _agent_fn(ctx, queue, issue, providers, env)
        stats = worker_loop(queue, fn, agent=args.agent, vendor=args.vendor, model=model, task=task,
                            runner=f"worker pool ({os.environ.get('LEDGERSLAB_WORKER_POOL')})",
                            reserve_usd=reserve, idle_exit=True)
        for k, v in stats.items():
            stats_total[k] = stats_total.get(k, 0) + v
        if args.once:
            break
    _out({"agent": args.agent, "vendor": args.vendor, **stats_total})
    return 0


def _next_task(queue: ElasticQueue) -> str | None:
    with queue.store._lock:
        row = queue.store.db.execute(
            "SELECT task FROM elastic_subtasks WHERE stage IN (?,?,?,?) ORDER BY created_at LIMIT 1",
            ROLES).fetchone()
    return row[0] if row else None


COMMANDS = {"fanout": fanout, "lane": lane, "merge": merge, "enqueue": enqueue, "worker": worker}


def cli(args) -> int:
    try:
        return COMMANDS[args.elastic_cmd](args)
    except ElasticRefused as exc:
        _out({"refused": str(exc), "model_calls": 0})
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(2)
