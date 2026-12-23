"""EAMAOL elastic layer (runtime/elastic.py). No model calls, no network."""
from __future__ import annotations

import json
import os
import subprocess
import threading

import pytest

from runtime import elastic as el
from runtime.elastic import (merge_back, BUILD, CANCELLED, DONE, FAILED, REDTEAM, REVIEW, VERIFY, PASS,
                             REJECT, ERROR, Cancelled, ElasticQueue, GithubMatrixRunner,
                             WorkerPoolRunner, decompose, integrate, merge_order, size_team,
                             snapshot, worker_loop)
from runtime.store import Store, StaleLease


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
        q.complete(c, PASS, spent_usd=0.01, branch="b")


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
    many = decompose(issue([f"item {i}" for i in range(200)]))
    assert len(many) == el.MAX_SUBTASKS


def test_team_size_follows_complexity_within_runner_budget_and_weekly():
    wide = issue([f"item {i} in `x/f{i}.py`" for i in range(30)], budget=20)
    p = size_team(wide, task_key="W", slots=100, weekly_remaining_usd=None, reserve_per_agent_usd=0.25)
    assert p.agents == 30 and p.limited_by == "complexity" and p.complexity["parallel_width"] == 30
    assert size_team(wide, task_key="W", slots=20, weekly_remaining_usd=None).agents == 20
    assert size_team(wide, task_key="W", slots=20, weekly_remaining_usd=None).limited_by == "runner"
    tight = size_team(wide, task_key="W", slots=100, weekly_remaining_usd=None, reserve_per_agent_usd=1.0)
    assert tight.agents == 15 and tight.limited_by == "budget"     # $15 after integration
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
    assert q.complete(c1, PASS, spent_usd=0.02) == REVIEW
    assert q.complete(c1, PASS, spent_usd=0.02) == REVIEW   # idempotent, recorded once
    assert q.subtasks("T")[0]["spent_usd"] == pytest.approx(0.02)


def test_independence_builder_never_checks_and_no_vendor_checks_twice():
    q, _, _ = make(n=1)
    b = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01)
    assert q.claim("a1b", "v1", "v1/m", task="T", reserve_usd=0.1) is None   # builder may not review
    r = q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1)
    q.complete(r, PASS, spent_usd=0.01)
    assert q.claim("a2b", "v2", "v2/m", task="T", reserve_usd=0.1) is None   # nor check twice
    t = q.claim("a3", "v3", "v3/m", task="T", reserve_usd=0.1)
    assert t.role == REDTEAM
    q.complete(t, REJECT, spent_usd=0.01)        # red team broke it: back to build
    assert q.subtasks("T")[0]["stage"] == BUILD
    assert q.claim("a3b", "v3", "v3/m", task="T", reserve_usd=0.1) is None   # a checker never rebuilds
    rebuild = q.claim("a1c", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert rebuild.role == BUILD
    q.complete(rebuild, PASS, spent_usd=0.01)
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
        q.complete(c, PASS, spent_usd=0.01)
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
    assert q.complete(c, PASS, spent_usd=0.01) == REVIEW


def test_cancel_stops_claims_and_records_inflight_spend():
    q, _, _ = make(n=3)
    c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.cancel("T", "AJ stopped it")
    assert q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1) is None
    with pytest.raises(Cancelled):
        q.heartbeat(c)
    assert q.complete(c, PASS, spent_usd=0.07) == CANCELLED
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
    q.complete(c, PASS, spent_usd=None)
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
                        reserve_usd=0.1, max_claims=1)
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
                                        "branch": f"elastic/T/{c.sid}"},
                    agent=f"w{i}", vendor=vendors[i % 4], model="m", task="T", reserve_usd=0.05,
                    idle_exit=False, sleep=lambda s: None, max_claims=None, poll_seconds=0)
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
            q.complete(c, PASS, spent_usd=0.001)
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
    rows = [{"sid": s, "stage": DONE, "depends_on": json.dumps(d), "branch": f"elastic/T/{s}"}
            for s, d in (("s2", ["s1"]), ("s1", []), ("s3", []), ("s4", []))]
    rows.append({"sid": "s5", "stage": DONE, "depends_on": "[]", "branch": None})
    assert [r["sid"] for r in merge_order(rows)] == ["s1", "s2", "s3", "s4", "s5"]
    out = integrate(repo, "staging", "elastic/T/combined", rows)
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
    assert merge_back(q, "T", "/nonexistent", "staging", "elastic/T/combined") is None
    for sid in ("s1", "s2"):
        through(q)
    calls = []

    def fake_git(*args, check=True):
        calls.append(args)
        bad = args[0] == "merge" and args[-1] == "b" and len([c for c in calls if c[0] == "merge"]) == 2
        return subprocess.CompletedProcess(args, 1 if bad else 0, "", "")
    out = merge_back(q, "T", "/repo", "staging", "elastic/T/combined", git=fake_git)
    assert out.merged == ["s1"] and out.conflicts == ["s2"]
    stages = {r["sid"]: r["stage"] for r in q.subtasks("T")}
    assert stages == {"s1": DONE, "s2": BUILD}
