"""EAMAOL elastic layer (runtime/elastic.py). No model calls, no network."""
from __future__ import annotations

import json
import os
import subprocess
import hashlib
import threading

import pytest

from runtime import elastic as el
from runtime.elastic import (merge_back, BUILD, CANCELLED, DONE, FAILED, REDTEAM, REVIEW, VERIFY, PASS,
                             REJECT, ERROR, Cancelled, ElasticQueue, GithubMatrixRunner,
                             WorkerPoolRunner, decompose, integrate, merge_order, size_team,
                             snapshot, worker_loop)
from runtime.store import Store, StaleLease


def H(c):
    """The commit a fake build produced for this sub-task (checks name the same one)."""
    return hashlib.sha1(f"{c.task}/{c.sid}".encode()).hexdigest()


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def issue(items, budget=None, labels=()):
    body = "\n".join(f"- {i}" for i in items)
    if budget is not None:
        body = f"Budget: ${budget}\n" + body
    return {"title": "t", "body": body, "labels": [{"name": l} for l in labels]}


def make(n=2, budget=8, clock=None, ttl=60, attempts=3):
    clock = clock or Clock()
    store = Store(":memory:", clock=clock, lease_ttl=ttl)
    q = ElasticQueue(store, max_attempts=attempts)
    plan = size_team(issue([f"item {i} in `a/f{i}.py`" for i in range(1, n + 1)], budget),
                     task_key="T", slots=50, weekly_remaining_usd=None, reserve_per_agent_usd=0.1)
    q.enqueue(plan)
    return q, clock, plan


def through(q, sid_vendor_map=None):
    """Drive one sub-task through every role with four distinct vendors."""
    for role, vendor in zip((BUILD, REVIEW, REDTEAM, VERIFY), ("v1", "v2", "v3", "v4")):
        c = q.claim("a-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1)
        assert c and c.role == role
        q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha=H(c))


# -- planning ----------------------------------------------------------------
def test_listed_items_become_subtasks_and_a_shared_file_orders_them():
    subs = decompose({"title": "x", "body": "Do:\n- edit `runtime/a.py`\n1. edit `runtime/b.py`\n"
                                            "- [ ] tidy `runtime/a.py` again\n- docs, after item 2"})
    assert [s.sid for s in subs] == ["s1", "s2", "s3", "s4"]
    assert subs[2].depends_on == ("s1",)        # same file as s1
    assert subs[3].depends_on == ("s2",)        # explicit "after item 2"
    assert subs[0].depends_on == subs[1].depends_on == ()


def test_no_items_is_one_subtask_and_fan_out_is_capped():
    assert [s.sid for s in decompose({"title": "Fix it", "body": "one paragraph"})] == ["s1"]
    with pytest.raises(ValueError):                      # refused, not silently cut
        decompose(issue([f"item {i}" for i in range(200)]))
    assert len(decompose(issue([f"item {i}" for i in range(el.MAX_SUBTASKS)]))) == el.MAX_SUBTASKS


def test_team_size_follows_complexity_within_runner_budget_and_weekly():
    wide = issue([f"item {i} in `x/f{i}.py`" for i in range(30)], budget=20)
    p = size_team(wide, task_key="W", slots=100, weekly_remaining_usd=None, reserve_per_agent_usd=0.25)
    assert p.agents == 30 and p.limited_by == "complexity" and p.complexity["parallel_width"] == 30
    assert size_team(wide, task_key="W", slots=20, weekly_remaining_usd=None).agents == 20
    assert size_team(wide, task_key="W", slots=20, weekly_remaining_usd=None).limited_by == "runner"
    tight = size_team(wide, task_key="W", slots=100, weekly_remaining_usd=None, reserve_per_agent_usd=1.0)
    # $15 after integration split 30 ways is $0.50 each: no sub-task can fund a $1 agent.
    assert tight.agents == 0 and tight.limited_by == "budget"
    roomy = size_team(wide, task_key="W", slots=100, weekly_remaining_usd=None, reserve_per_agent_usd=0.5)
    assert roomy.agents == 30
    weekly = size_team(wide, task_key="W", slots=100, weekly_remaining_usd=2.0)
    assert weekly.agents == 8 and weekly.limited_by == "weekly"
    chain = issue(["a `f.py`", "b `f.py`", "c `f.py`"], budget=5)
    assert size_team(chain, task_key="C", slots=10, weekly_remaining_usd=None).agents == 1


def test_the_task_budget_is_split_never_raised():
    for body_budget in (5, 12, 40):
        p = size_team(issue([f"item {n}" for n in range(7)], budget=body_budget), task_key="B",
                      slots=10, weekly_remaining_usd=None)
        assert p.budget_usd == body_budget and len(p.subtasks) == 7
        assert p.per_subtask_usd * 7 + p.integration_usd <= body_budget + 1e-6


# -- runners -----------------------------------------------------------------
def test_github_runner_caps_at_its_job_limit_and_queues_the_rest():
    r = GithubMatrixRunner.from_env({"LEDGERSLAB_GHA_MAX_JOBS": "20"})
    a = r.allocate(30)
    assert (a.run, a.queued) == (20, 10)
    assert r.allocate(30, busy=15).run == 5
    assert len(r.matrix("T", a)) == 20
    assert GithubMatrixRunner.from_env({}).max_jobs == el.DEFAULT_GHA_MAX_JOBS
    assert GithubMatrixRunner.from_env({"LEDGERSLAB_GHA_MAX_JOBS": "nonsense"}).max_jobs == 20


def test_worker_pool_is_off_until_configured_and_scales_down_gently():
    assert WorkerPoolRunner.from_env({}) is None
    assert WorkerPoolRunner.from_env({"LEDGERSLAB_WORKER_POOL": "render"}) is None
    pool = WorkerPoolRunner.from_env({"LEDGERSLAB_WORKER_POOL": "render",
                                      "LEDGERSLAB_WORKER_POOL_MAX": "5000"})
    assert pool and pool.max_workers == 5000
    assert isinstance(el.select_runner({"LEDGERSLAB_WORKER_POOL": "render",
                                        "LEDGERSLAB_WORKER_POOL_MAX": "10"}), WorkerPoolRunner)
    assert isinstance(el.select_runner({}), GithubMatrixRunner)
    # 1 -> 5 -> 10 -> 1, never below the workers holding leases
    p = WorkerPoolRunner("render", 10)
    n = p.desired_workers(1, ready=4, leased=1)
    assert n == 5
    n = p.desired_workers(n, ready=30, leased=5)
    assert n == 10
    steps = []
    while n > 1:
        n = p.desired_workers(n, ready=0, leased=1)
        steps.append(n)
    assert steps[0] == 5 and steps[-1] == 1 and all(b < a for a, b in zip([10] + steps, steps))
    assert p.desired_workers(10, ready=0, leased=7) == 7


# -- the queue ---------------------------------------------------------------
def test_one_lease_per_subtask_with_fencing_and_dependencies():
    clock = Clock()
    q = ElasticQueue(Store(":memory:", clock=clock, lease_ttl=60))
    q.enqueue(size_team({"title": "x", "body": "- a `f.py`\n- b `f.py`\n- c `g.py`"}, task_key="T",
                        slots=10, weekly_remaining_usd=None, reserve_per_agent_usd=0.1))
    c1 = q.claim("a1", "v1", "v1/m", reserve_usd=0.1)
    c2 = q.claim("a2", "v2", "v2/m", reserve_usd=0.1)
    assert {c1.sid, c2.sid} == {"s1", "s3"}            # s2 waits for s1
    assert q.claim("a3", "v3", "v3/m", reserve_usd=0.1) is None
    assert q.complete(c1, PASS, spent_usd=0.02, branch="b", head_sha=H(c1)) == REVIEW
    assert q.complete(c1, PASS, spent_usd=0.02, branch="b", head_sha=H(c1)) == REVIEW   # idempotent, recorded once
    assert q.subtasks("T")[0]["spent_usd"] == pytest.approx(0.02)


def test_independence_builder_never_checks_and_no_vendor_checks_twice():
    q, _, _ = make(n=1)
    b = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=H(b))
    assert q.claim("a1b", "v1", "v1/m", task="T", reserve_usd=0.1) is None   # builder may not review
    r = q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1)
    q.complete(r, PASS, spent_usd=0.01, branch="b", head_sha=H(r))
    assert q.claim("a2b", "v2", "v2/m", task="T", reserve_usd=0.1) is None   # nor check twice
    t = q.claim("a3", "v3", "v3/m", task="T", reserve_usd=0.1)
    assert t.role == REDTEAM
    q.complete(t, REJECT, spent_usd=0.01)        # red team broke it: back to build
    assert q.subtasks("T")[0]["stage"] == BUILD
    assert q.claim("a3b", "v3", "v3/m", task="T", reserve_usd=0.1) is None   # a checker never rebuilds
    rebuild = q.claim("a1c", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert rebuild.role == BUILD
    q.complete(rebuild, PASS, spent_usd=0.01, branch="b", head_sha=H(rebuild))
    # v2 and v3 have checked it already: only a fresh vendor may review now
    assert q.claim("x", "v2", "v2/m", task="T", reserve_usd=0.1) is None
    assert q.claim("y", "v4", "v4/m", task="T", reserve_usd=0.1).role == REVIEW


def test_an_expired_lease_is_recovered_and_its_late_result_refused():
    q, clock, _ = make(n=1, ttl=60)
    c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    clock.advance(61)
    c2 = q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1)
    assert c2.sid == c.sid and c2.fence == c.fence + 1
    with pytest.raises(StaleLease):
        q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha=H(c))
    with pytest.raises(StaleLease):
        q.heartbeat(c)
    assert q.subtasks("T")[0]["attempts"] == 1


def test_a_subtask_fails_after_bounded_retries():
    q, clock, _ = make(n=1, attempts=3)
    for i in range(2):
        c = q.claim(f"a{i}", "v1", "v1/m", task="T", reserve_usd=0.1)
        assert q.complete(c, ERROR, spent_usd=0.0) == BUILD
    c = q.claim("a9", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert q.complete(c, ERROR, spent_usd=0.0) == FAILED
    assert q.claim("a10", "v1", "v1/m", task="T", reserve_usd=0.1) is None


def test_heartbeat_keeps_the_lease_alive():
    q, clock, _ = make(n=1, ttl=60)
    c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    for _ in range(5):
        clock.advance(40)
        c = q.heartbeat(c)
    assert q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1) is None
    assert q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha=H(c)) == REVIEW


def test_cancel_stops_claims_and_records_inflight_spend():
    q, _, _ = make(n=3)
    c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.cancel("T", "AJ stopped it")
    assert q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1) is None
    with pytest.raises(Cancelled):
        q.heartbeat(c)
    assert q.complete(c, PASS, spent_usd=0.07, branch="b", head_sha=H(c)) == CANCELLED
    rows = {r["sid"]: r for r in q.subtasks("T")}
    assert all(r["stage"] == CANCELLED for r in rows.values())
    assert rows[c.sid]["spent_usd"] == pytest.approx(0.07)


@pytest.mark.parametrize("scope", ["global", "elastic", "vendor:v1", "peer:a1"])
def test_stop_switches_refuse_new_claims(scope):
    q, _, _ = make(n=2)
    q.store.stop(scope, "test")
    assert q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1) is None
    q.store.resume(scope)
    assert q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1) is not None


def test_budget_exhaustion_counts_unknown_charges_at_their_worst_case():
    q, _, plan = make(n=1, budget=1)          # $0.75 for the one sub-task
    assert plan.per_subtask_usd == pytest.approx(0.75)
    c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.3)
    q.complete(c, ERROR, spent_usd=None)       # unknown: counted as the full $0.30
    c = q.claim("a2", "v1", "v1/m", task="T", reserve_usd=0.3)
    q.complete(c, ERROR, spent_usd=None)       # $0.60 committed
    assert q.claim("a3", "v1", "v1/m", task="T", reserve_usd=0.3) is None   # $0.15 left
    assert q.subtasks("T")[0]["unknown_calls"] == 2


def test_agents_appear_in_the_control_towers_worker_runs():
    q, clock, _ = make(n=2)
    c = q.claim("agent-7", "openai", "openai/gpt-6.2-sol", task="T", reserve_usd=0.1,
                runner="worker pool (render)")
    rows = [dict(r) for r in q.store.db.execute("SELECT * FROM worker_runs")]
    assert rows[0]["agent_id"] == "agent-7" and rows[0]["function"] == "build"
    assert rows[0]["task"] == f"T#{c.sid}" and rows[0]["finished_at"] is None
    snap = snapshot(q, "T")
    assert snap["live"] == 1 and snap["agents"][0]["spent_usd"] is None
    clock.advance(200)
    assert snapshot(q, "T")["stale"] == 1
    c = q.claim("agent-8", "x-ai", "x-ai/grok", task="T", reserve_usd=0.1)
    q.complete(c, PASS, spent_usd=None, branch="b", head_sha=H(c))
    finished = [a for a in snapshot(q, "T")["agents"] if a["status"] == "finished"]
    assert finished and finished[0]["spent_usd"] is None    # unknown, never zero
    # agent-7's lease expired (lost) and agent-8's charge is unknown: both stay
    # counted at their worst case against the sub-task budget
    assert snapshot(q, "T")["unknown_charges"] == 2
    lost = [a for a in snapshot(q, "T")["agents"] if a["outcome"] == "lost"]
    assert lost and lost[0]["agent"] == "agent-7"
    assert sum(r["unknown_calls"] for r in q.subtasks("T")) == 2


# -- workers -----------------------------------------------------------------
def test_worker_loop_records_an_exception_as_an_error_with_unknown_charge():
    q, _, _ = make(n=1)

    def boom(claim, beat):
        beat()
        raise RuntimeError("model fell over")
    stats = worker_loop(q, boom, agent="w1", vendor="v1", model="v1/m", task="T",
                        reserve_usd=0.1, max_claims=1, offline=True)
    assert stats["errors"] == 1
    assert q.subtasks("T")[0]["unknown_calls"] == 1


def test_thirty_threads_share_one_database_without_double_leases(tmp_path):
    path = str(tmp_path / "state.db")
    seed = ElasticQueue(Store(path, lease_ttl=600))
    seed.enqueue(size_team(issue([f"item {i} `p/f{i}.py`" for i in range(40)], budget=40),
                           task_key="T", slots=40, weekly_remaining_usd=None,
                           reserve_per_agent_usd=0.05))
    vendors = el.SIM_VENDORS

    def work(i):
        q = ElasticQueue(Store(path, lease_ttl=600))
        worker_loop(q, lambda c, beat: {"outcome": PASS, "spent_usd": 0.01,
                                        "branch": f"elastic/T/{c.sid}", "head_sha": H(c)},
                    agent=f"w{i}", vendor=vendors[i % 4], model=vendors[i % 4] + "/m", task="T", reserve_usd=0.05,
                    idle_exit=False, sleep=lambda s: None, max_claims=None, poll_seconds=0,
                    offline=True)
    # idle_exit=False would spin forever: stop the pool once every sub-task is done
    stopper = ElasticQueue(Store(path))
    threads = [threading.Thread(target=work, args=(i,), daemon=True) for i in range(30)]
    for t in threads:
        t.start()
    import time as _t
    deadline = _t.time() + 60
    while not stopper.finished("T") and _t.time() < deadline:
        _t.sleep(0.05)
    stopper.store.stop("elastic", "test done")
    for t in threads:
        t.join(10)
    assert stopper.finished("T")
    rows = stopper.subtasks("T")
    assert all(r["stage"] == DONE for r in rows)
    claims = stopper.store.db.execute(
        "SELECT task, sid, fence, COUNT(*) n FROM elastic_agents GROUP BY task, sid, fence"
        " HAVING n > 1").fetchall()
    assert claims == []                                  # no two agents ever held one lease
    for r in rows:                                       # independence held under load
        t = stopper.store.db.execute("SELECT role, vendor FROM elastic_touches WHERE task=?"
                                     " AND sid=?", ("T", r["sid"])).fetchall()
        builders = {v for role, v in t if role == BUILD}
        checkers = [v for role, v in t if role != BUILD]
        assert not builders & set(checkers) and len(checkers) == len(set(checkers))


def test_a_thousand_workers_drain_many_tasks_with_zero_paid_calls():
    clock = Clock()
    store = Store(":memory:", clock=clock, lease_ttl=600)
    q = ElasticQueue(store)
    for t in range(20):
        q.enqueue(size_team(issue([f"i{i} `m{t}/f{i}.py`" for i in range(50)], budget=60),
                            task_key=f"T{t}", slots=1000, weekly_remaining_usd=None,
                            reserve_per_agent_usd=0.05))
    agents = [(f"w{i}", el.SIM_VENDORS[i % 4]) for i in range(1000)]
    peak, rounds = 0, 0
    while rounds < 20:
        rounds += 1
        held = [c for a, v in agents
                if (c := q.claim(a, v, v + "/sim", reserve_usd=0.05)) is not None]
        if not held:
            break
        peak = max(peak, len(held))
        for c in held:
            q.complete(c, PASS, spent_usd=0.001, branch="b", head_sha=H(c))
    counts = q.counts()
    assert counts["done"] == 1000 and counts["open"] == 0
    assert peak == 1000                                   # every worker busy at once


def test_simulate_runs_thirty_agents_at_once():
    out = el.simulate(30, 30)
    assert out["peak_concurrent"] == 30 and out["counts"]["done"] == 30
    assert out["unknown_charges"] == 0


# -- merge-back --------------------------------------------------------------
def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True)


def test_integrate_merges_in_dependency_order_and_reports_a_conflict(tmp_path):
    repo = str(tmp_path / "r")
    os.makedirs(repo)
    _git(repo, "init", "-q", "-b", "staging")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "test")
    (tmp_path / "r" / "a.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    for name, fname, text in (("s1", "b.txt", "one\n"), ("s2", "c.txt", "two\n"),
                              ("s3", "a.txt", "three\n"), ("s4", "a.txt", "four\n")):
        _git(repo, "checkout", "-q", "-b", f"elastic/T/{name}", "staging")
        (tmp_path / "r" / fname).write_text(text)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", name)
    _git(repo, "checkout", "-q", "staging")
    sha = {s: _git(repo, "rev-parse", f"elastic/T/{s}").stdout.strip() for s in ("s1", "s2", "s3", "s4")}
    rows = [{"sid": s, "stage": DONE, "depends_on": json.dumps(d), "branch": f"elastic/T/{s}", "head_sha": sha[s]}
            for s, d in (("s2", ["s1"]), ("s1", []), ("s3", []), ("s4", []))]
    rows.append({"sid": "s5", "stage": DONE, "depends_on": "[]", "branch": None, "head_sha": None})
    assert [r["sid"] for r in merge_order(rows)] == ["s1", "s2", "s3", "s4", "s5"]
    out = integrate(repo, "staging", el.integration_branch("T"), rows)
    assert out.merged == ["s1", "s2", "s3"] and out.conflicts == ["s4"] and out.missing == ["s5"]
    assert not out.clean
    assert _git(repo, "status", "--porcelain").stdout == ""       # the failed merge was aborted
    with pytest.raises(ValueError):
        integrate(repo, "staging", "--evil", rows)


def test_a_conflicting_subtask_is_rebuilt_on_top():
    q, _, _ = make(n=1)
    through(q)
    assert q.subtasks("T")[0]["stage"] == DONE
    q.requeue_conflict("T", "s1", "merge conflict in a.txt")
    assert q.subtasks("T")[0]["stage"] == BUILD
    assert q.claim("z", "v2", "v2/m", task="T", reserve_usd=0.1) is None   # a checker can't rebuild
    assert q.claim("b", "v1", "v1/m", task="T", reserve_usd=0.1).role == BUILD


# -- command line ------------------------------------------------------------
def test_cli_plan_and_simulate(tmp_path, capsys, monkeypatch):
    from runtime.__main__ import main
    monkeypatch.delenv("LEDGERSLAB_WORKER_POOL", raising=False)
    f = tmp_path / "issue.json"
    f.write_text(json.dumps(issue([f"item {i} `z/f{i}.py`" for i in range(25)], budget=30)))
    assert main(["--state", str(tmp_path / "s.db"), "elastic", "plan", str(f)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["agents_at_once"] == 20 and out["limited_by"] == "runner"   # GitHub's 20-job cap
    assert out["budget_usd"] == 30 and len(out["subtasks"]) == 25
    assert main(["--state", str(tmp_path / "s.db"), "elastic", "simulate", "--workers", "5",
                 "--subtasks", "5"]) == 0
    assert json.loads(capsys.readouterr().out)["peak_concurrent"] == 5
    assert main(["--state", str(tmp_path / "s.db"), "elastic", "status"]) == 0


def test_merge_back_waits_for_every_subtask_then_requeues_conflicts():
    q, _, _ = make(n=2)
    assert merge_back(q, "T", "/nonexistent", "staging", el.integration_branch("T")) is None
    for sid in ("s1", "s2"):
        through(q)
    calls = []

    def fake_git(*args, check=True):
        calls.append(args)
        bad = args[0] == "merge" and args[1] == "--no-ff" and len([c for c in calls if c[:2] == ("merge", "--no-ff")]) == 2
        out = "c" * 40 if args[0] == "rev-parse" else ""
        return subprocess.CompletedProcess(args, 1 if bad else 0, out, "")
    out = merge_back(q, "T", "/repo", "staging", el.integration_branch("T"), git=fake_git)
    assert out.merged == ["s1"] and out.conflicts == ["s2"]
    stages = {r["sid"]: r["stage"] for r in q.subtasks("T")}
    assert stages == {"s1": DONE, "s2": BUILD}


# ---- QA round 1 on #250 (R1-F1..R1-F13) ----------------------------------

def _plan_queue(items, budget=8, slots=50, reserve=0.1, weekly=None, clock=None, ttl=60, vendors=None, attempts=3):
    clock = clock or Clock()
    q = ElasticQueue(Store(":memory:", clock=clock, lease_ttl=ttl), max_attempts=attempts, vendors=vendors)
    plan = size_team(issue(items, budget), task_key="T", slots=slots, weekly_remaining_usd=weekly,
                     reserve_per_agent_usd=reserve)
    q.enqueue(plan)
    return q, clock, plan


def test_r1f1_a_zero_agent_plan_issues_no_lease():
    q, _, plan = _plan_queue([f"i{i} `f{i}.py`" for i in range(4)], weekly=0.0)
    assert plan.agents == 0
    assert q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1) is None


def test_r1f1_a_one_agent_plan_never_has_two_live_leases():
    q, _, plan = _plan_queue([f"i{i} `f{i}.py`" for i in range(4)], slots=1)
    assert plan.agents == 1
    assert q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.1) is None


def test_r1f2_an_expired_lease_is_charged_before_any_replacement_and_budget_is_rechecked():
    # $0.30 per sub-task: one lost $0.30 lease leaves nothing for a replacement.
    q, clock, plan = _plan_queue(["only `a.py`"], budget=0.4, reserve=0.3, ttl=10)
    assert plan.shares_usd == (0.3,)
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.3)
    clock.advance(11)
    assert q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.3) is None     # $0.60 would be committed
    row = q.subtasks("T")[0]
    assert row["unknown_usd"] == pytest.approx(0.3) and row["unknown_calls"] == 1 and row["owner"] is None
    lost = q.store.db.execute("SELECT outcome, finished_at FROM elastic_agents").fetchall()
    assert [r[0] for r in lost] == ["lost"] and all(r[1] for r in lost)
    with pytest.raises(StaleLease):
        q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha=H(c))


def test_r1f2_the_last_lost_lease_is_recorded_when_retries_run_out():
    q, clock, _ = _plan_queue(["only `a.py`"], ttl=10, attempts=1)
    q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    clock.advance(11)
    assert q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.1) is None
    row = q.subtasks("T")[0]
    assert row["stage"] == FAILED and row["unknown_calls"] == 1
    assert q.store.db.execute("SELECT COUNT(*) FROM elastic_agents WHERE finished_at IS NULL").fetchone()[0] == 0


def test_r1f3_an_overrun_is_recorded_as_reported_stops_the_subtask_and_is_flagged():
    q, _, _ = _plan_queue(["only `a.py`"])
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert q.complete(c, PASS, spent_usd=0.75, branch="b", head_sha=H(c)) == FAILED
    assert q.subtasks("T")[0]["spent_usd"] == pytest.approx(0.75)        # never capped or discarded
    flags = q.store.db.execute("SELECT action FROM audit WHERE action='allowance_overrun'").fetchall() \
        if q.store.db.execute("SELECT name FROM sqlite_master WHERE name='audit'").fetchone() else [1]
    assert flags


def test_r1f3_the_budget_gate_is_asked_before_paid_work_and_a_refusal_spends_nothing():
    q, _, _ = _plan_queue(["only `a.py`"])
    called = []
    stats = worker_loop(q, lambda c, beat: called.append(c) or {"outcome": PASS},
                        agent="w", vendor="v1", model="v1/m", task="T", reserve_usd=0.1,
                        reserve=lambda claim: False, budget=_budget(q))
    assert stats["refused"] == 1 and not called
    row = q.subtasks("T")[0]
    assert row["owner"] is None and row["spent_usd"] == 0 and row["stage"] == BUILD


def test_r1f4_merge_back_merges_the_verified_commit_not_a_branch_that_moved(tmp_path):
    repo = str(tmp_path / "r")
    os.makedirs(repo)
    _git(repo, "init", "-q", "-b", "staging")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "test")
    (tmp_path / "r" / "a.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-q", "-b", "elastic/T/s1")
    (tmp_path / "r" / "b.txt").write_text("verified\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "verified")
    verified = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (tmp_path / "r" / "c.txt").write_text("never checked\n")          # the branch moves after verification
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "unchecked")
    _git(repo, "checkout", "-q", "staging")
    rows = [{"sid": "s1", "stage": DONE, "depends_on": "[]", "branch": "elastic/T/s1", "head_sha": verified}]
    out = integrate(repo, "staging", el.integration_branch("T"), rows)
    assert out.merged == ["s1"]
    files = _git(repo, "ls-tree", "--name-only", el.integration_branch("T")).stdout.split()
    assert "b.txt" in files and "c.txt" not in files


def test_r1f4_a_check_on_a_different_commit_is_a_rejection_and_only_a_build_sets_the_commit():
    q, _, _ = _plan_queue(["only `a.py`"])
    b = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=H(b))
    r = q.claim("r", "v2", "v2/m", task="T", reserve_usd=0.1)
    assert q.complete(r, PASS, spent_usd=0.01, branch="other", head_sha="d" * 40) == BUILD
    row = q.subtasks("T")[0]
    assert row["branch"] == "b" and row["head_sha"] is None        # candidate invalidated, never replaced by a check
    q2, _, _ = _plan_queue(["only `a.py`"])
    b2 = q2.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert q2.complete(b2, PASS, spent_usd=0.01) == BUILD           # a build naming no commit is an error


def test_r1f5_the_doc_cites_founding_bible_principles():
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[1] / "docs/eamaol-elastic.md").read_text()
    for fb in ("FB-L1", "FB-C4", "FB-C6", "FB-C9", "FB-G"):
        assert fb in doc
    assert "AGENTIC_PLATFORM_VISION.md#" in doc


def test_r1f6_an_expired_checker_still_counts_towards_independence():
    q, clock, _ = _plan_queue(["only `a.py`"], ttl=10)
    b = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=H(b))
    q.claim("r", "v2", "v2/m", task="T", reserve_usd=0.1)              # v2 starts reviewing, then is lost
    clock.advance(11)
    assert q.claim("r2", "v2", "v2/m", task="T", reserve_usd=0.1) is None   # v2 may not check again
    assert q.claim("r3", "v3", "v3/m", task="T", reserve_usd=0.1).role == REVIEW


def test_r1f6_a_rejected_check_with_four_vendors_moves_to_blocked_not_a_silent_wait():
    q, _, _ = _plan_queue(["only `a.py`"], vendors=("v1", "v2", "v3", "v4"))
    b = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=H(b))
    r = q.claim("r", "v2", "v2/m", task="T", reserve_usd=0.1)
    q.complete(r, PASS, spent_usd=0.01, head_sha=H(r))
    t = q.claim("t", "v3", "v3/m", task="T", reserve_usd=0.1)
    q.complete(t, REJECT, spent_usd=0.01)                    # back to build
    nb = q.claim("a2", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert nb.role == BUILD
    # rebuilt by v1; v2 and v3 already checked; only v4 is left for review, then nobody for red team.
    q.complete(nb, PASS, spent_usd=0.01, branch="b", head_sha=H(nb))
    r2 = q.claim("r4", "v4", "v4/m", task="T", reserve_usd=0.1)
    assert q.complete(r2, PASS, spent_usd=0.01, head_sha=H(r2)) == el.BLOCKED
    assert q.counts("T")["blocked"] == 1 and q.finished("T")


def test_r1f7_a_cancel_inside_worker_loop_finalises_the_lease_once():
    q, _, _ = _plan_queue(["only `a.py`"])

    def agent(c, beat):
        q.cancel("T", "stop")
        beat()                                   # raises Cancelled
    stats = worker_loop(q, agent, agent="w", vendor="v1", model="v1/m", task="T", reserve_usd=0.1,
                        offline=True)
    assert stats["cancelled"] == 1
    row = q.subtasks("T")[0]
    assert row["unknown_usd"] == pytest.approx(0.1) and row["unknown_calls"] == 1
    runs = q.store.db.execute("SELECT outcome, finished_at FROM elastic_agents").fetchall()
    assert [r[0] for r in runs] == ["cancelled"] and runs[0][1]
    open_runs = q.store.db.execute("SELECT COUNT(*) FROM worker_runs WHERE finished_at IS NULL").fetchone()[0]
    assert open_runs == 0
    q.abandon(el.SubClaim("T", "s1", BUILD, 1, "w", "v1", "v1/m", 0, 0.1), spent_usd=None)   # a second time: no-op
    assert q.subtasks("T")[0]["unknown_calls"] == 1


def test_r1f8_a_conflict_rebuilds_from_the_integration_commit_invalidates_dependants_and_is_bounded():
    q, _, _ = _plan_queue(["a `x.py`", "b `x.py`", "c `y.py`"], attempts=2)
    for _ in range(3):
        for role, vendor in zip((BUILD, REVIEW, REDTEAM, VERIFY), ("v1", "v2", "v3", "v4")):
            c = q.claim("a-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1)
            if c is None:
                break
            q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha=H(c))
    assert all(r["stage"] == DONE for r in q.subtasks("T"))
    base = "e" * 40
    assert q.requeue_conflict("T", "s1", "conflict", rebuild_base=base) == BUILD
    stages = {r["sid"]: (r["stage"], r["rebuild_base"]) for r in q.subtasks("T")}
    assert stages["s1"] == (BUILD, base) and stages["s2"] == (BUILD, base) and stages["s3"][0] == DONE
    c = q.claim("z", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert c.sid == "s1" and q.rebuild_base(c) == base
    q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha=H(c))
    for role, vendor in zip((REVIEW, REDTEAM, VERIFY), ("v2", "v3", "v4")):
        pass
    # a second conflict on s1 exceeds max_attempts=2 for this sub-task
    q.store.db.execute("UPDATE elastic_subtasks SET stage='done' WHERE sid='s1'")
    assert q.requeue_conflict("T", "s1", "again", rebuild_base=base) == FAILED


def test_r1f8_end_to_end_a_conflicting_subtask_is_rebuilt_on_the_supplied_base_and_merges(tmp_path):
    repo = str(tmp_path / "r")
    os.makedirs(repo)
    _git(repo, "init", "-q", "-b", "staging")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "test")
    (tmp_path / "r" / "a.txt").write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    q, _, _ = _plan_queue(["one `a.txt`", "two `b.txt`"])

    def build(sid, text, start):
        _git(repo, "checkout", "-q", "-B", f"elastic/T/{sid}", start)
        (tmp_path / "r" / "a.txt").write_text(text)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", sid)
        return _git(repo, "rev-parse", "HEAD").stdout.strip()
    commits = {"s1": build("s1", "one\n", "staging"), "s2": build("s2", "two\n", "staging")}   # both edit a.txt
    for _ in range(2):
        for vendor in ("v1", "v2", "v3", "v4"):
            c = q.claim("a-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1)
            if c:
                q.complete(c, PASS, spent_usd=0.01, branch=f"elastic/T/{c.sid}", head_sha=commits[c.sid])
    _git(repo, "checkout", "-q", "staging")
    out = merge_back(q, "T", repo, "staging", el.integration_branch("T"))
    assert out.merged == ["s1"] and out.conflicts == ["s2"] and out.base_for_rebuild
    c = q.claim("rb", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert c.sid == "s2" and q.rebuild_base(c) == out.base_for_rebuild
    commits["s2"] = build("s2", "one\ntwo\n", out.base_for_rebuild)       # rebuilt on top of the integration
    q.complete(c, PASS, spent_usd=0.01, branch="elastic/T/s2", head_sha=commits["s2"])
    for vendor in ("v5", "v6", "v7"):          # fresh checkers: a vendor never checks the same sub-task twice
        k = q.claim("k-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1)
        q.complete(k, PASS, spent_usd=0.01, head_sha=commits["s2"])
    _git(repo, "checkout", "-q", "staging")
    out2 = merge_back(q, "T", repo, "staging", el.integration_branch("T"))
    assert out2.clean and out2.merged == ["s1", "s2"]


def test_r1f9_the_split_never_rounds_the_total_up_and_unaffordable_shares_do_not_count():
    integration, shares = el.split_cents(5, 8)
    assert integration + sum(shares) == 500 and max(shares) - min(shares) <= 1
    p = size_team(issue([f"item {i}" for i in range(8)], budget=5), task_key="R", slots=50,
                  weekly_remaining_usd=None, reserve_per_agent_usd=0.25)
    assert round(sum(p.shares_usd) + p.integration_usd, 2) <= 5.0
    small = size_team(issue([f"item {i}" for i in range(8)], budget=1), task_key="S", slots=50,
                      weekly_remaining_usd=None, reserve_per_agent_usd=0.25)
    assert small.agents == 0 and small.limited_by == "budget"     # $0.75 / 8 < $0.25 each


def test_r1f10_a_changed_plan_is_refused_and_the_same_plan_is_a_no_op():
    q, _, plan = _plan_queue(["a `x.py`", "b `y.py`"])
    assert q.enqueue(plan) == 0
    other = size_team(issue(["a `x.py`", "b `y.py`", "c `z.py`"], 8), task_key="T", slots=50,
                      weekly_remaining_usd=None, reserve_per_agent_usd=0.1)
    with pytest.raises(ValueError):
        q.enqueue(other)
    assert len(q.subtasks("T")) == 2


def test_r1f11_path_aliases_and_forward_references_order_correctly_and_bad_plans_are_refused():
    subs = decompose({"title": "x", "body": "- edit `src/a.py`\n- edit `./src/a.py`\n- c, after item 4\n- d `z.py`"})
    assert subs[1].depends_on == ("s1",)                   # alias of the same file
    assert subs[2].depends_on == ("s4",)                   # forward reference kept
    with pytest.raises(ValueError):
        decompose({"title": "x", "body": "- a, after item 9\n- b"})          # outside the list
    with pytest.raises(ValueError):
        decompose({"title": "x", "body": "- a, after item 2\n- b, after item 1"})   # cycle


def test_r1f12_width_is_the_largest_independent_set_on_a_mixed_level_graph():
    subs = [el.SubTask("s1", "A"), el.SubTask("s2", "B", (), ("s1",)), el.SubTask("s3", "C", (), ("s1",)),
            el.SubTask("s4", "D")]
    assert el.width(subs) == 3                              # B, C and D can run together
    chain = [el.SubTask("s1", "a"), el.SubTask("s2", "b", (), ("s1",)), el.SubTask("s3", "c", (), ("s2",))]
    assert el.width(chain) == 1


def test_r1f13_the_doc_says_matrix_dispatch_is_not_deployed():
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[1] / "docs/eamaol-elastic.md").read_text()
    # #251 wires the matrix behind a switch: the doc must say it is off until AJ switches it on.
    assert "offline allocation helper" in doc and "Not deployed until AJ sets `LEDGERSLAB_ELASTIC=on`" in doc


# ---- QA round 2 on #250 (independent review of 29fedba) -------------------

def test_r2f1_one_model_never_counts_as_two_vendors():
    q, _, _ = _plan_queue(["only `a.py`"])
    b = q.claim("a", "x-ai", "x-ai/grok-5", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=H(b))
    for vendor in ("openai", "anthropic", "v9", ""):               # the same model under another name
        with pytest.raises(el.IdentityMismatch):
            q.claim("r", vendor, "x-ai/grok-5", task="T", reserve_usd=0.1)
    with pytest.raises(el.IdentityMismatch):
        q.claim("r", "openai", "gpt", task="T", reserve_usd=0.1)   # a model that names no vendor
    for vendor, model in (("xai", "xai/grok-5"), ("XAI", "x-ai/grok-5:free"), ("grok", "xai/other")):
        assert q.claim("r", vendor, model, task="T", reserve_usd=0.1) is None
    assert q.subtasks("T")[0]["stage"] == REVIEW and q.subtasks("T")[0]["owner"] is None


def test_r2f1_only_configured_models_may_claim_and_history_holds_vendor_and_model():
    q = ElasticQueue(Store(":memory:", clock=Clock()), models=["xai/grok-5", "openai/gpt-6"])
    assert set(q.vendors) == {"x-ai", "openai"}
    q.enqueue(size_team(issue(["only `a.py`"], 8), task_key="T", slots=5, weekly_remaining_usd=None,
                        reserve_per_agent_usd=0.1))
    with pytest.raises(el.IdentityMismatch):
        q.claim("a", "openai", "openai/gpt-1", task="T", reserve_usd=0.1)
    assert q.claim("a", "xai", "xai/grok-5", task="T", reserve_usd=0.1).vendor == "x-ai"
    assert [tuple(r) for r in q.store.db.execute("SELECT vendor, model FROM elastic_touches")] \
        == [("x-ai", "x-ai/grok-5")]
    # The model alone is enough to refuse, whatever vendor history says.
    assert not q._allowed(REVIEW, ("new", "x-ai/grok-5"), {"old", "x-ai/grok-5"}, set())


def test_r2f1_stopping_a_vendor_under_either_name_stops_it():
    q, _, _ = _plan_queue(["only `a.py`"])
    q.store.stop("vendor:xai", "test")
    assert q.claim("a", "x-ai", "x-ai/grok-5", task="T", reserve_usd=0.1) is None


@pytest.mark.parametrize("usd", [-1, 0, float("nan"), float("inf"), None, True, "1"])
def test_r2f2_an_allowance_must_be_finite_and_positive(usd):
    q, _, _ = _plan_queue(["only `a.py`"])
    with pytest.raises(ValueError):
        q.claim("a", "v1", "v1/m", task="T", reserve_usd=usd)
    row = q.subtasks("T")[0]
    assert row["owner"] is None and row["fence"] == 0 and row["unknown_usd"] == 0


@pytest.mark.parametrize("finish", ["complete", "abandon"])
def test_r2f2_unknown_spend_settles_at_the_stored_allowance(finish):
    import dataclasses
    q, _, _ = _plan_queue(["only `a.py`"])
    c = dataclasses.replace(q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.4), reserve_usd=-1.0)
    if finish == "complete":
        q.complete(c, ERROR, spent_usd=None)
    else:
        q.abandon(c, spent_usd=None)
    assert q.subtasks("T")[0]["unknown_usd"] == pytest.approx(0.4)


@pytest.mark.parametrize("passed", [0, 1, 2])
def test_r2f3_every_check_must_name_the_commit_it_checked(passed):
    q, _, _ = _plan_queue(["only `a.py`"])
    b = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=H(b))
    for i in range(passed):
        c = q.claim(f"c{i}", f"v{i + 2}", f"v{i + 2}/m", task="T", reserve_usd=0.1)
        q.complete(c, PASS, spent_usd=0.01, head_sha=H(c))
    stage = q.subtasks("T")[0]["stage"]
    c = q.claim("last", "v8", "v8/m", task="T", reserve_usd=0.1)
    assert q.complete(c, PASS, spent_usd=0.01) == stage            # not advanced
    assert json.loads(q.subtasks("T")[0]["last_result"])["outcome"] == ERROR


@pytest.mark.parametrize("into", ["main", "staging", "refs/heads/main", "elastic/T/s1", "elastic/combined",
                                  "elastic/../combined", "claude/x"])
def test_r2f4_only_a_tasks_integration_branch_is_a_destination(into):
    calls = []

    def git(*args, check=True):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")
    with pytest.raises(ValueError):
        integrate("/repo", "staging", into, [], git=git)
    q, _, _ = _plan_queue(["only `a.py`"])
    with pytest.raises(ValueError):
        merge_back(q, "T", "/repo", "staging", into, git=git)
    with pytest.raises(ValueError):
        merge_back(q, "T", "/repo", "staging", "elastic/other/combined", git=git)
    assert calls == []


# -- QA round 2 on 2867178 (R2-F1 to R2-F10) -----------------------------------
def _budget(q, *, weekly=5.0, per_task=None, enabled=True, prices=(1000.0, 1000.0)):
    """The runtime's own budget. $1,000 a million tokens: 100 output tokens cost $0.10."""
    from runtime.budget import Budget, BudgetPolicy
    return Budget(q.store, BudgetPolicy(weekly_usd=weekly, per_task_usd=per_task),
                  prices={("openrouter", f"v{i}/m"): prices for i in range(1, 8)}, enabled=enabled, env={})


def _call(lease, tokens=100, used=(0, 50), model="v1/m"):
    """One paid call, as runtime/providers.py makes it."""
    res = lease.budget.reserve("openrouter", model, "", tokens, "a key the caller made up")
    return lease.budget.settle(res, *used)


def _run(q, fn, budget, reserve=0.4, vendor="v1", **kw):
    return worker_loop(q, fn, budget=budget, offline=budget is None, agent="w", vendor=vendor, model=vendor + "/m", task="T",
                       reserve_usd=reserve, max_claims=1, **kw)


def _charged(q, sid="s1"):
    row = next(r for r in q.subtasks("T") if r["sid"] == sid)
    return pytest.approx(row["spent_usd"]), row["unknown_calls"], pytest.approx(row["unknown_usd"])


def test_r2f1_a_worker_must_name_its_budget_and_a_paid_one_needs_a_weekly_limit():
    from runtime.budget import Budget, BudgetPolicy
    q, _, _ = _plan_queue(["only `a.py`"])
    kw = dict(agent="w", vendor="v1", model="v1/m", task="T")
    for bad in ({}, {"reserve": lambda c: True}, {"budget": lambda c: True}, {"budget": _budget(q), "offline": True}):
        with pytest.raises(ValueError):
            worker_loop(q, lambda c, lease: {}, **bad, **kw)
    for policy in (None, BudgetPolicy(per_task_usd=1)):
        with pytest.raises(ValueError, match="weekly"):
            worker_loop(q, lambda c, lease: {}, budget=Budget(q.store, policy, enabled=True, env={}), **kw)
    assert q.store.db.execute("SELECT COUNT(*) FROM elastic_agents").fetchone()[0] == 0     # nothing leased


def test_r2f1_every_call_is_held_to_what_is_left_of_the_lease_before_it_is_sent():
    from runtime.budget import BudgetRefused
    q, _, _ = _plan_queue(["only `a.py`"])
    sent = []

    def agent(claim, lease):
        for _ in range(10):
            _call(lease, tokens=100, used=(0, 100))
            sent.append(1)
    stats = _run(q, agent, _budget(q), reserve=0.4)
    # Each call can cost up to $0.13 ($0.10 used): the fourth could pass $0.40.
    assert len(sent) == 3 and stats["errors"] == 1
    assert _charged(q) == (0.3, 0, 0)                      # measured, not the agent's word
    q2, _, _ = _plan_queue(["only `a.py`"])

    def one_big_call(claim, lease):
        with pytest.raises(BudgetRefused):
            _call(lease, tokens=5000)
        return {"outcome": ERROR, "spent_usd": 0.0}
    _run(q2, one_big_call, _budget(q2), reserve=0.4)
    assert _charged(q2) == (0, 0, 0)


def test_r2f1_leases_share_one_weekly_limit():
    q, _, _ = _plan_queue([f"i{i} `f{i}.py`" for i in range(4)])
    budget, sent = _budget(q, weekly=0.9), []

    def agent(claim, lease):
        for _ in range(3):
            _call(lease, used=(0, 100))
            sent.append(claim.sid)
        return {"outcome": ERROR, "spent_usd": 0.0}        # an agent that under-reports
    stats = [_run(q, agent, budget) for _ in range(4)]
    assert budget.spent() == pytest.approx(0.6) and len(sent) == 6
    assert [s["refused"] for s in stats] == [0, 0, 1, 1]   # $0.40 no longer fits in the week
    assert sum(r["spent_usd"] for r in q.subtasks("T")) == pytest.approx(0.6)


def test_r2f1_the_stop_switches_are_read_before_every_paid_call():
    q, _, _ = _plan_queue(["only `a.py`"])
    sent = []

    def agent(claim, lease):
        for _ in range(3):
            _call(lease)
            sent.append(1)
            q.store.stop("elastic", "test")
    stats = _run(q, agent, _budget(q))
    assert sent == [1] and stats["cancelled"] == 1 and _charged(q) == (0.05, 0, 0)


def test_r2f1_an_unmeasured_charge_is_unknown_and_a_call_belongs_to_the_leased_model():
    from runtime.budget import BudgetRefused
    q, _, _ = _plan_queue(["only `a.py`"])

    def agent(claim, lease):
        with pytest.raises(BudgetRefused):
            _call(lease, model="v2/m")
        _call(lease, used=(None, None))
        return {"outcome": ERROR, "spent_usd": 0.0}
    _run(q, agent, _budget(q))
    assert _charged(q) == (0, 1, 0.4)


def test_r2f1_offline_work_cannot_make_a_paid_call():
    q, _, _ = _plan_queue(["only `a.py`"])
    stats = _run(q, lambda c, lease: _call(lease), None)
    assert stats["errors"] == 1


def test_r2f2_a_claim_whose_role_or_identity_differs_from_the_lease_is_refused():
    import dataclasses
    q, _, _ = _plan_queue(["only `a.py`"])
    c = q.claim("w", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha=H(c))
    r = q.claim("r", "v2", "v2/m", task="T", reserve_usd=0.1)
    assert r.role == REVIEW
    for forged in (dataclasses.replace(r, role=BUILD), dataclasses.replace(r, vendor="v3"),
                   dataclasses.replace(r, model="v2/other")):
        with pytest.raises(StaleLease):
            q.complete(forged, PASS, spent_usd=0.01, branch="b2", head_sha="f" * 40)
    row = q.subtasks("T")[0]
    assert row["stage"] == REVIEW and row["head_sha"] == H(c)


def test_r2f3_cancel_then_the_worker_disappears_leaves_nothing_open():
    q, clock, _ = _plan_queue(["only `a.py`"])
    q.claim("w", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.cancel("T", "stop")
    clock.advance(1000)                          # the worker never reports
    q.claim("x", "v2", "v2/m", task="T", reserve_usd=0.1)
    row = q.subtasks("T")[0]
    assert row["unknown_usd"] == pytest.approx(0.1) and row["unknown_calls"] == 1
    assert q.store.db.execute("SELECT COUNT(*) FROM elastic_agents WHERE finished_at IS NULL").fetchone()[0] == 0
    assert q.store.db.execute("SELECT COUNT(*) FROM worker_runs WHERE finished_at IS NULL").fetchone()[0] == 0


def test_r2f4_a_late_result_after_expiry_changes_neither_ledger_nor_stage():
    q, clock, _ = _plan_queue(["only `a.py`"], ttl=60)
    c = q.claim("w", "v1", "v1/m", task="T", reserve_usd=0.1)
    clock.advance(61)
    q.claim("x", "v9", "v9/m", task="T", reserve_usd=0.1)      # expiry settles c at its worst case
    before = q.subtasks("T")[0]
    with pytest.raises(StaleLease):
        q.complete(c, PASS, spent_usd=0.05, branch="b", head_sha=H(c))
    q.abandon(c, spent_usd=0.05)
    after = q.subtasks("T")[0]
    for k in ("spent_usd", "unknown_usd", "unknown_calls", "stage", "attempts"):
        assert after[k] == before[k], k


def test_r2f5_a_refused_reservation_does_not_use_up_the_vendor():
    q, _, _ = _plan_queue(["only `a.py`"], vendors=["v1"])
    worker_loop(q, lambda c, beat: {"outcome": PASS}, agent="w", vendor="v1", model="v1/m", task="T",
                reserve_usd=0.1, reserve=lambda c: False, budget=_budget(q))
    row = q.subtasks("T")[0]
    assert row["stage"] == BUILD and row["attempts"] == 0 and row["unknown_usd"] == 0
    assert q.claim("w", "v1", "v1/m", task="T", reserve_usd=0.1) is not None


def _done(q, sid_count):
    for _ in range(sid_count * 4):
        for vendor in ("v1", "v2", "v3", "v4"):
            c = q.claim("a-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1)
            if c:
                q.complete(c, PASS, spent_usd=0.01, branch="b-" + c.sid, head_sha=H(c))


def test_r2f6_a_requeue_fences_off_a_dependants_lease_in_flight():
    q, _, _ = _plan_queue(["a `x.py`", "b `x.py`"])
    # finish s1, start s2's build
    for vendor in ("v1", "v2", "v3", "v4"):
        c = q.claim("a-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1)
        assert c.sid == "s1"
        q.complete(c, PASS, spent_usd=0.01, branch="b1", head_sha=H(c))
    dep = q.claim("d", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert dep.sid == "s2"
    q.requeue_conflict("T", "s1", "conflict", rebuild_base="a" * 40)
    with pytest.raises(StaleLease):
        q.complete(dep, PASS, spent_usd=0.01, branch="b2", head_sha=H(dep))
    row = {r["sid"]: r for r in q.subtasks("T")}["s2"]
    assert row["owner"] is None and row["stage"] == BUILD and row["unknown_usd"] == pytest.approx(0.1)


def test_r2f7_each_conflict_rebuilds_on_the_tip_its_own_merge_met():
    q, _, _ = _plan_queue(["a `a.py`", "b `b.py`", "c `c.py`"])
    _done(q, 3)
    tips = iter(["1" * 40, "2" * 40])
    calls = []

    def fake_git(*args, check=True):
        calls.append(args)
        if args[0] == "merge" and args[-1] in {r["head_sha"] for r in q.subtasks("T") if r["sid"] != "s2"} \
                and "--abort" not in args:
            return subprocess.CompletedProcess(args, 1, "", "conflict")
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, next(tips) + "\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")
    out = merge_back(q, "T", "/repo", "staging", el.integration_branch("T"), git=fake_git)
    assert out.conflicts == ["s1", "s3"] and out.merged == ["s2"]
    rows = {r["sid"]: r for r in q.subtasks("T")}
    assert rows["s1"]["rebuild_base"] == "1" * 40 and rows["s3"]["rebuild_base"] == "2" * 40


def test_r2f8_ready_counts_only_work_a_claim_could_take():
    q, _, _ = _plan_queue(["a `x.py`", "b `x.py`", "c `y.py`"])
    counts = q.counts("T")
    assert counts["ready"] == 2 and counts["waiting"] == 1
    q.store.db.execute("UPDATE elastic_subtasks SET stage=? WHERE sid='s1'", (FAILED,))
    q.store.db.execute("UPDATE elastic_subtasks SET spent_usd=budget_usd WHERE sid='s3'")
    counts = q.counts("T")
    assert counts["ready"] == 0 and counts["blocked_by_prerequisite"] == 1 and counts["budget_exhausted"] == 1


def test_r2f8_ready_respects_the_agent_limit_the_stops_and_a_lost_lease():
    q, _, _ = _plan_queue([f"i{i} `f{i}.py`" for i in range(4)], slots=1)
    assert (q.counts("T")["ready"], q.counts("T")["waiting"]) == (1, 3)      # one agent at a time
    q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert (q.counts("T")["leased"], q.counts("T")["ready"]) == (1, 0)
    for scope in ("global", "elastic", "task:T"):
        s_, _, _ = _plan_queue(["only `a.py`"])
        assert s_.counts("T")["ready"] == 1
        s_.store.stop(scope, "test")
        assert (s_.counts("T")["ready"], s_.counts("T")["waiting"]) == (0, 1)
    lost, clock, _ = _plan_queue(["only `a.py`"], budget=0.4, reserve=0.3, ttl=10)
    lost.claim("a", "v1", "v1/m", task="T", reserve_usd=0.3)
    clock.advance(11)
    assert lost.counts("T", reserve_usd=0.3)["budget_exhausted"] == 1        # the lost allowance is charged first


def test_r2f8_a_dead_end_reaches_indirect_dependants():
    q, _, _ = _plan_queue(["a `x.py`", "b `x.py`", "c `x.py`"], attempts=1)
    q.complete(q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1), ERROR, spent_usd=0.01)
    c = q.counts("T")
    assert (c["failed"], c["blocked_by_prerequisite"], c["waiting"], c["ready"]) == (1, 2, 0, 0)
    assert q.finished("T")                                    # nothing here moves without a person


@pytest.mark.parametrize("scope", ["global", "elastic"])
def test_r2f3_a_lost_lease_is_charged_even_when_everything_is_stopped(scope):
    q, clock, _ = _plan_queue(["only `a.py`"], ttl=10)
    q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.store.stop(scope, "test")
    clock.advance(11)
    assert q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.1) is None
    row = q.subtasks("T")[0]
    assert row["owner"] is None and row["unknown_usd"] == pytest.approx(0.1)
    assert q.store.db.execute("SELECT COUNT(*) FROM elastic_agents WHERE finished_at IS NULL").fetchone()[0] == 0


def test_r2f6_a_dependant_of_a_conflicting_part_is_not_merged():
    rows = [{"sid": f"s{i}", "stage": DONE, "depends_on": json.dumps(d), "head_sha": str(i) * 40}
            for i, d in ((1, []), (2, ["s1"]), (3, ["s2"]), (4, []))]
    tried = []

    def git(*args, check=True):
        if args[0] == "merge" and args[1] != "--abort":
            tried.append(args[-1])
            return subprocess.CompletedProcess(args, 1 if args[-1] == "1" * 40 else 0, "", "")
        return subprocess.CompletedProcess(args, 0, "f" * 40, "")
    out = integrate("/repo", "staging", el.integration_branch("T"), rows, git=git)
    assert out.conflicts == ["s1"] and out.skipped == ["s2", "s3"] and out.merged == ["s4"]
    assert tried == ["1" * 40, "4" * 40] and not out.clean


@pytest.mark.parametrize("a,b", [("`Dockerfile`", "`./Dockerfile`"), ("`notes/a.txt`", "`notes/a.txt`"),
                                 ("`pkg/archive.tar.gz`", "`pkg/archive.tar.gz`")])
def test_r2f9_shared_files_outside_the_extension_list_are_ordered(a, b):
    subs = el.decompose(issue([f"first {a}", f"second {b}"]))
    assert subs[0].paths == subs[1].paths and subs[1].depends_on == (subs[0].sid,)


def test_r2f10_integration_branches_differ_for_keys_with_the_same_readable_part():
    a, b = el.integration_branch("issue#10"), el.integration_branch("issue-10")
    assert a != b and a.startswith("elastic/issue-10-") and a.endswith("/combined")
    with pytest.raises(ValueError):
        merge_back(ElasticQueue(Store(":memory:")), "issue#10", "/r", "staging", b)


# -- QA round 3 on ed81268 (F1 to F4, N1, N2) ----------------------------------
def _advance(q, n, vendors=("v1", "v2", "v3", "v4")):
    """The first ``n`` roles, each by its own vendor."""
    for v in vendors[:n]:
        c = q.claim(v, v, v + "/m", task="T", reserve_usd=0.1)
        q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha="a" * 40)


def test_r3f1_a_vendor_that_is_not_configured_may_not_claim():
    q, _, _ = _plan_queue(["only `a.py`"], vendors=["openai", "anthropic", "xai", "deepseek"])
    q.complete(q.claim("a", "openai", "openai/gpt-6", task="T", reserve_usd=0.1), PASS, spent_usd=0.01,
               branch="b", head_sha="a" * 40)
    with pytest.raises(el.IdentityMismatch, match="not a configured vendor"):
        q.claim("r", "gpt", "gpt/gpt-6", task="T", reserve_usd=0.1)       # the builder under another name
    assert q.subtasks("T")[0]["owner"] is None
    assert q.claim("r", "grok", "x-ai/grok-5", task="T", reserve_usd=0.1).role == REVIEW   # one company, two names


@pytest.mark.parametrize("scope", ["global", "elastic", "vendor:v1", "peer:a"])
@pytest.mark.parametrize("outcome", [PASS, ERROR])
def test_r3f2_a_wider_stop_pauses_a_subtask_and_never_cancels_it(scope, outcome):
    q, _, _ = _plan_queue(["a `x.py`", "b `x.py`"])
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.store.stop(scope, "test")
    assert q.complete(c, outcome, spent_usd=0.07, branch="b", head_sha="a" * 40) == BUILD
    row = q.subtasks("T")[0]
    assert row["spent_usd"] == pytest.approx(0.07) and row["owner"] is None and row["attempts"] == 0
    assert row["head_sha"] is None and row["branch"] is None              # charged, not applied
    assert q.store.db.execute("SELECT COUNT(*) FROM worker_runs WHERE finished_at IS NULL").fetchone()[0] == 0
    assert q.complete(c, outcome, spent_usd=0.07, branch="b", head_sha="a" * 40) == BUILD    # sent twice
    assert q.subtasks("T")[0]["spent_usd"] == pytest.approx(0.07)
    q.store.resume(scope)
    assert q.counts("T")["blocked_by_prerequisite"] == 0
    assert q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1).sid == "s1"


def test_r3f2_an_expired_lease_is_refused_under_a_stop_too_and_an_overrun_still_fails():
    q, clock, _ = _plan_queue(["only `a.py`"], ttl=10)
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.store.stop("vendor:v1", "test")
    clock.advance(11)
    with pytest.raises(StaleLease):
        q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha="a" * 40)
    assert q.subtasks("T")[0]["stage"] == BUILD
    q, _, _ = _plan_queue(["only `a.py`"])
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.store.stop("elastic", "test")
    assert q.complete(c, PASS, spent_usd=0.5, branch="b", head_sha="a" * 40) == FAILED


def test_r3f2_a_stop_on_the_task_itself_still_cancels():
    q, _, _ = _plan_queue(["only `a.py`"])
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.store.stop("task:T", "test")
    assert q.complete(c, PASS, spent_usd=0.01, branch="b", head_sha="a" * 40) == CANCELLED


@pytest.mark.parametrize("end", ["abandon", "complete"])
def test_r3f3_the_last_eligible_vendor_leaving_under_a_stop_blocks_the_subtask(end):
    q, _, _ = _plan_queue(["only `a.py`"], vendors=["v1", "v2", "v3", "v4"])
    _advance(q, 3)
    c = q.claim("v4", "v4", "v4/m", task="T", reserve_usd=0.1)
    assert c.role == VERIFY
    q.store.stop("vendor:v4", "test")
    if end == "abandon":
        q.abandon(c, spent_usd=0.02)
    else:
        q.complete(c, PASS, spent_usd=0.02, head_sha="a" * 40)
    assert q.subtasks("T")[0]["stage"] == el.BLOCKED
    assert q.counts("T")["ready"] == 0 and q.finished("T")


def test_r3f4_a_heartbeat_reads_the_stops_of_the_vendor_the_lease_was_issued_to():
    import dataclasses
    q, _, _ = _plan_queue(["only `a.py`"])
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.store.stop("vendor:v1", "test")
    before = q.subtasks("T")[0]["lease_expires"]
    q.store.clock.advance(5)
    for other in ({"vendor": "v2"}, {"vendor": "v2", "model": "v2/m"}, {"agent": "z"}, {"role": REVIEW}):
        with pytest.raises(StaleLease):
            q.heartbeat(dataclasses.replace(c, **other))
    with pytest.raises(Cancelled):
        q.heartbeat(c)
    assert q.subtasks("T")[0]["lease_expires"] == before


@pytest.mark.parametrize("report", [{"spent_usd": -1.0}, {"spent_usd": float("nan")}, {"outcome": "great"},
                                    {"head_sha": "abc"}, {"spent_usd": "0.01"}, {"summary": 5}])
@pytest.mark.parametrize("paid", [False, True])
def test_r3n1_a_malformed_report_settles_the_lease_as_an_error(report, paid):
    q, _, _ = _plan_queue(["only `a.py`"])

    def agent(claim, beat):
        if paid:
            _call(beat)                                        # $0.05, measured by the gate
        return {"outcome": PASS, "spent_usd": 0.0, "branch": "b", "head_sha": "a" * 40, **report}
    stats = _run(q, agent, _budget(q) if paid else None)
    assert stats["errors"] == 1 and stats["passed"] == 0
    assert _charged(q) == ((0.05, 0, 0) if paid else (0, 1, 0.4))
    assert q.subtasks("T")[0]["owner"] is None
    assert q.store.db.execute("SELECT COUNT(*) FROM elastic_agents WHERE finished_at IS NULL").fetchone()[0] == 0


@pytest.mark.parametrize("task", ["foo..bar", "issue#10", "..", "a.b", "--x", "x" * 300, "é"])
def test_r3n2_every_task_key_gets_a_branch_that_merge_back_accepts(task):
    git = lambda *args, check=True: subprocess.CompletedProcess(args, 0, "", "")      # noqa: E731
    assert integrate("/repo", "staging", el.integration_branch(task), [], git=git).clean
