"""EAMAOL elastic runs, part 2 (runtime/elastic_run.py, runtime/elastic_cli.py).
Real agents are replaced by fakes: zero paid calls, no network."""
from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path

import pytest

from runtime import elastic_run as er
from runtime.elastic import (BUILD, DONE, ERROR, PASS, REDTEAM, REJECT, REVIEW, VERIFY, ElasticQueue,
                             size_team, worker_loop)
from runtime.store import StaleLease, Store

ROOT = Path(__file__).parents[1]
TEAM = [("openai", "openai/m"), ("anthropic", "anthropic/m"), ("x-ai", "x-ai/m"),
        ("deepseek", "deepseek/m")]
SECRET = b"s" * 40


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def issue(n, budget=40, labels=(), number=77, author=1):
    body = f"Budget: ${budget}\n" + "\n".join(f"- item {i} in `pkg/m{i}.py`" for i in range(1, n + 1))
    return {"number": number, "title": "elastic demo", "body": body, "state": "open",
            "labels": [{"name": l} for l in labels], "user": {"id": author}}


def plan_for(iss, slots=20):
    return size_team(iss, task_key=f"issue#{iss['number']}", slots=slots,
                     weekly_remaining_usd=300, reserve_per_agent_usd=0.25)


class Chat:
    """A fake provider: every call costs ``cost`` (None = unknown)."""

    def __init__(self, cost=0.01, on_call=None):
        self.cost, self.on_call, self.calls = cost, on_call, 0

    def chat(self, *a, **k):
        self.calls += 1
        if self.on_call:
            self.on_call(self.calls)
        return types.SimpleNamespace(cost_usd=self.cost, text="{}")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "staging")
    git(r, "config", "user.email", "t@t")
    git(r, "config", "user.name", "t")
    (r / "README.md").write_text("x\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "base")
    return r


def fake_agent(repo, chats, calls, *, verdicts=None):
    """The fake behind ``run_agent``: one model call per role, a real file
    and commit for a build, and each role's own finish."""
    verdicts = verdicts or {}

    def run_agent(provider, ws, mode, text, task_key):
        provider.chat("system", [], 100, task_key)
        calls.append((mode, task_key))
        if mode == "build":
            sid = task_key.split("#", 2)[-1].split(":")[0]
            ws["file"] = (f"pkg/{sid}.py", f"# built for {sid}\n")
            return types.SimpleNamespace(status="finished", tests_passed=True, summary="ok", edits=1)
        status = verdicts.get(mode, {"improve": "pass", "redteam": "held", "verify": "pass"}[mode])
        return types.SimpleNamespace(status=status, tests_passed=True, summary=status, edits=0)

    def push(ws, branch, message):
        path, text = ws["file"]
        git(repo, "checkout", "-q", "-B", branch, "staging")
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", message)
        sha = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "staging")
        return sha

    def providers(vendor, model, task_key, cap):
        return chats.setdefault(vendor, Chat())
    return run_agent, push, providers


def agent_fn(queue, iss, repo, chats, calls, journal=None, **kw):
    run_agent, push, providers = fake_agent(repo, chats, calls, **kw)
    return er.make_agent_fn(queue, iss, providers=providers, workspace=lambda c, r: {},
                            run_agent=run_agent, push=push, journal=journal)


# -- end to end ---------------------------------------------------------------
def test_a_25_item_task_runs_on_20_matrix_jobs_and_merges_into_one_pull_request(repo):
    iss = issue(25)
    plan = plan_for(iss, slots=20)
    jobs = er.matrix(plan, 20)
    assert len(jobs) == 20 and sorted(s for j in jobs for s in j["sids"].split(",")) == sorted(
        s.sid for s in plan.subtasks)
    chats, calls, journal, signed = {}, [], [], []
    for job in jobs:   # each matrix job has its own runner and its own state
        q = ElasticQueue(Store(":memory:", clock=Clock()))
        fn = agent_fn(q, iss, repo, chats, calls, journal=journal.append)
        out = er.run_lane(q, plan, job["sids"].split(","), fn, TEAM)
        signed.append(er.sign_results(SECRET, plan.task, job["job"], out["results"]))
    # every sub-task was built, reviewed, red-teamed and verified: 100 agent runs
    assert len(calls) == 25 * 4
    assert {m for m, _ in calls} == {"build", "improve", "redteam", "verify"}
    # each sub-task's four roles were four different vendors (signed journal)
    by_sid: dict = {}
    for rec in journal:
        by_sid.setdefault(rec["sid"], []).append(rec["vendor"])
    assert all(len(set(v)) == 4 for v in by_sid.values()) and len(by_sid) == 25
    # the merge job checks every signature and opens exactly one pull request
    merge_q = ElasticQueue(Store(":memory:", clock=Clock()))
    er.import_results(merge_q, plan, [er.verify_results(SECRET, s, plan.task) for s in signed])
    prs = []
    report = er.finish(merge_q, plan, str(repo), "staging", push_branch=lambda b: git(repo, "rev-parse", b),
                       open_pr=lambda b, h, r: prs.append((b, h)) or 101)
    assert report["pr"] == 101 and len(prs) == 1
    assert report["done"] == 25 and report["unknown_charges"] == 0
    assert report["spent_known_usd"] == pytest.approx(25 * 4 * 0.01)
    files = git(repo, "ls-tree", "-r", "--name-only", prs[0][0]).split()
    assert all(f"pkg/s{i}.py" in files for i in range(1, 26))
    assert report["spent_worst_case_usd"] <= plan.budget_usd


def test_twenty_pool_workers_share_one_queue(repo):
    iss = issue(25)
    plan = plan_for(iss, slots=20)
    q = ElasticQueue(Store(":memory:", clock=Clock()))
    q.enqueue(plan)
    chats, calls = {}, []
    fn = agent_fn(q, iss, repo, chats, calls)
    workers = [(f"w{i}", TEAM[i % 4]) for i in range(20)]
    for _ in range(200):
        if q.finished(plan.task):
            break
        for name, (vendor, model) in workers:
            worker_loop(q, fn, agent=name, vendor=vendor, model=model, task=plan.task,
                        max_claims=1, reserve_usd=0.25)
    assert q.counts(plan.task)["done"] == 25
    assert sum(c.calls for c in chats.values()) == 100


# -- crash, stop, budget ------------------------------------------------------
def test_a_crashed_worker_loses_its_lease_and_its_late_result_is_refused(repo):
    clock = Clock()
    store = Store(":memory:", clock=clock, lease_ttl=60)
    q = ElasticQueue(store)
    iss = issue(1)
    q.enqueue(plan_for(iss))
    lost = q.claim("dead", "openai", "openai/m", task="issue#77", reserve_usd=0.5)
    clock.advance(61)          # it crashed: no heartbeat
    chats, calls = {}, []
    stats = worker_loop(q, agent_fn(q, iss, repo, chats, calls), agent="alive", vendor="anthropic",
                        model="anthropic/m", task="issue#77", max_claims=1, reserve_usd=0.5)
    assert stats["passed"] == 1
    row = q.subtasks("issue#77")[0]
    assert row["stage"] == REVIEW and row["unknown_usd"] == pytest.approx(0.5)  # never zero
    with pytest.raises(StaleLease):
        q.complete(lost, PASS, spent_usd=0.0)


def test_a_stop_mid_run_ends_the_work_before_the_next_model_call(repo):
    store = Store(":memory:", clock=Clock())
    q = ElasticQueue(store)
    iss = issue(3)
    q.enqueue(plan_for(iss))
    stopped = lambda n: store.stop("elastic", "test", "human") if n == 1 else None
    chats = {"openai": Chat(on_call=stopped)}
    calls = []
    run_agent, push, _ = fake_agent(Path("."), chats, calls)
    pushes = []
    fn = er.make_agent_fn(q, iss, providers=lambda v, m, k, c: chats.setdefault(v, Chat(on_call=stopped)),
                          workspace=lambda c, r: {}, run_agent=run_agent,
                          push=lambda *a: pushes.append(a), journal=None)
    stats = worker_loop(q, fn, agent="w", vendor="openai", model="openai/m", task="issue#77",
                        reserve_usd=0.25)
    assert chats["openai"].calls == 1          # nothing after the stop
    assert stats["cancelled"] == 1 and pushes == []
    assert q.claim("w2", "anthropic", "anthropic/m", task="issue#77") is None


def test_budget_exhaustion_mid_run_stops_claims_and_opens_no_pull_request(repo):
    iss = issue(2, budget=2)           # $2 split over 2 sub-tasks, a quarter kept back
    plan = plan_for(iss)
    q = ElasticQueue(Store(":memory:", clock=Clock()))
    q.enqueue(plan)
    reserve = round(plan.per_subtask_usd / 2, 4)   # two claims' worth per sub-task
    chats = {v: Chat(cost=reserve) for v, _ in TEAM}
    calls = []
    fn = agent_fn(q, iss, repo, chats, calls)
    for _ in range(10):
        for vendor, model in TEAM:
            worker_loop(q, fn, agent=vendor, vendor=vendor, model=model, task=plan.task,
                        max_claims=1, reserve_usd=reserve)
    rows = q.subtasks(plan.task)
    assert all(r["stage"] == REDTEAM for r in rows)   # built and reviewed, then out of money
    assert all(r["spent_usd"] <= r["budget_usd"] + 1e-9 for r in rows)
    report = er.finish(q, plan, str(repo), "staging", push_branch=lambda b: "x",
                       open_pr=lambda *a: pytest.fail("no PR without every part done"))
    assert report["pr"] is None


def test_a_claim_never_spends_more_than_its_allowance():
    q = ElasticQueue(Store(":memory:", clock=Clock()))
    iss = issue(1)
    q.enqueue(plan_for(iss))
    seen = []
    fn = er.make_agent_fn(q, iss, providers=lambda v, m, k, cap: seen.append(cap) or Chat(),
                          workspace=lambda c, r: {},
                          run_agent=lambda p, ws, mode, t, k: p.chat() and types.SimpleNamespace(
                              status="finished", tests_passed=False, summary="", edits=0),
                          push=None)
    c = q.claim("w", "openai", "openai/m", task="issue#77", reserve_usd=0.3)
    out = fn(c, lambda: c)
    assert seen == [0.3] and out["outcome"] == ERROR   # build without passing tests
    assert out["spent_usd"] == 0.01


def test_an_unknown_charge_is_reported_as_unknown_not_zero():
    q = ElasticQueue(Store(":memory:", clock=Clock()))
    iss = issue(1)
    q.enqueue(plan_for(iss))
    fn = er.make_agent_fn(q, iss, providers=lambda *a: Chat(cost=None), workspace=lambda c, r: {},
                          run_agent=lambda p, ws, mode, t, k: p.chat() and types.SimpleNamespace(
                              status="finished", tests_passed=True, summary="", edits=0),
                          push=lambda *a: "abc")
    c = q.claim("w", "openai", "openai/m", task="issue#77", reserve_usd=0.3)
    assert fn(c, lambda: c)["spent_usd"] is None


# -- gates ----------------------------------------------------------------------
@pytest.mark.parametrize("change", [
    {"labels": [{"name": "hold"}]}, {"labels": [{"name": "needs-human"}]},
    {"state": "closed"}, {"number": 8}, {"user": {"id": 999}}, {"pull_request": {}}])
def test_held_closed_untrusted_or_excluded_issues_are_refused(change):
    with pytest.raises(er.ElasticRefused):
        er.check_issue({**issue(3), **change}, {1})


def test_a_task_bigger_than_the_week_left_waits_and_nothing_is_raised():
    plan = plan_for(issue(5, budget=40))
    with pytest.raises(er.ElasticRefused, match="more than the week has left"):
        er.check_budget(plan, 30.0)
    with pytest.raises(er.ElasticRefused, match="unknown"):
        er.check_budget(plan, None)
    er.check_budget(plan, 40.0)
    assert plan.budget_usd == 40


def test_elastic_runs_are_off_until_switched_on():
    with pytest.raises(er.ElasticRefused, match="off"):
        er.require_enabled({})
    with pytest.raises(er.ElasticRefused, match="STOP"):
        er.require_enabled({"LEDGERSLAB_ELASTIC": "on", "LEDGERSLAB_STOP": "true"})
    er.require_enabled({"LEDGERSLAB_ELASTIC": "on"})


def test_every_real_command_refuses_while_off_with_no_model_calls(capsys, monkeypatch):
    from runtime import elastic_cli
    monkeypatch.delenv("LEDGERSLAB_ELASTIC", raising=False)
    for cmd in elastic_cli.COMMANDS:
        assert elastic_cli.cli(types.SimpleNamespace(elastic_cmd=cmd)) == 2
        assert json.loads(capsys.readouterr().out)["model_calls"] == 0


# -- independence and the signed hand-off -------------------------------------
def test_verdicts_map_each_roles_own_finish():
    assert er.verdict(BUILD, "finished", True) == PASS
    assert er.verdict(BUILD, "finished", False) == ERROR
    assert er.verdict(REDTEAM, "broken", True) == REJECT
    assert er.verdict(REDTEAM, "held", True) == PASS
    assert er.verdict(VERIFY, "reject", True) == REJECT
    assert er.verdict(REVIEW, "abandoned", True) == ERROR


def test_a_tampered_or_foreign_result_is_refused():
    rec = er.sign_results(SECRET, "issue#77", 1, [{"sid": "s1"}])
    er.verify_results(SECRET, rec, "issue#77")
    with pytest.raises(er.ElasticRefused, match="signed"):
        er.verify_results(SECRET, {**rec, "body": rec["body"].replace("s1", "s2")}, "issue#77")
    with pytest.raises(er.ElasticRefused, match="another task"):
        er.verify_results(SECRET, rec, "issue#78")


def _done(sid, touches):
    return {"sid": sid, "stage": DONE, "branch": "b", "head_sha": "h", "spent_usd": 0.0,
            "unknown_calls": 0, "unknown_usd": 0.0, "touches": touches}


def test_the_merge_job_refuses_self_review_duplicates_and_unknown_parts():
    plan = plan_for(issue(2))
    q = lambda: ElasticQueue(Store(":memory:", clock=Clock()))
    good = [["build", "a"], ["review", "b"], ["redteam", "c"], ["verify", "d"]]
    er.import_results(q(), plan, [{"results": [_done("s1", good)]}])
    with pytest.raises(er.ElasticRefused, match="three other vendors"):
        er.import_results(q(), plan, [{"results": [_done("s1", good[:3] + [["verify", "a"]])]}])
    with pytest.raises(er.ElasticRefused, match="two jobs"):
        er.import_results(q(), plan, [{"results": [_done("s1", good)]}, {"results": [_done("s1", good)]}])
    with pytest.raises(er.ElasticRefused, match="unknown sub-task"):
        er.import_results(q(), plan, [{"results": [_done("s9", good)]}])


def test_lanes_keep_dependent_items_together_and_never_exceed_the_job_limit():
    body = "Budget: $20\n- edit `a.py`\n- edit `b.py`\n- edit `a.py` again\n" + "\n".join(
        f"- item {i} in `c{i}.py`" for i in range(30))
    plan = plan_for({"number": 5, "title": "t", "body": body})
    groups = er.lanes(plan)
    assert ["s1", "s3"] in groups
    jobs = er.pack(groups, 7)
    assert len(jobs) == 7 and sum(len(j) for j in jobs) == len(plan.subtasks)
    assert any({"s1", "s3"} <= set(j) for j in jobs)


def test_the_elastic_workflow_does_nothing_unless_switched_on():
    text = (ROOT / ".github/workflows/elastic.yml").read_text()
    jobs = text.split("\njobs:\n", 1)[1]
    assert jobs.count("    if: vars.LEDGERSLAB_ELASTIC == 'on'") == 3
    assert "workflow_dispatch" in text and "push:" not in text and "schedule" not in text


# ---- merging the fixed #250 (QA round 1) into #251 ------------------------

def test_a_lane_keeps_each_subtasks_exact_share_of_the_budget():
    plan = plan_for(issue(5), slots=5)
    sub = er.only(plan, ["s2", "s4"])
    full = dict(zip((s.sid for s in plan.subtasks), plan.shares_usd))
    assert [s.sid for s in sub.subtasks] == ["s2", "s4"]
    assert sub.shares_usd == (full["s2"], full["s4"])
    again = er.plan_from_record(er.plan_record(plan))
    assert again.shares_usd == plan.shares_usd


def test_a_checker_that_edits_never_changes_the_verified_commit(repo):
    from runtime.store import Store
    iss = issue(1)
    plan = plan_for(iss, slots=1)
    q = er.ElasticQueue(Store(":memory:"))
    q.enqueue(plan)
    chats, calls = {}, []
    run_agent, push, providers = fake_agent(repo, chats, calls)
    pushed = []

    def editing_reviewer(provider, ws, mode, text, task_key):
        out = run_agent(provider, ws, mode, text, task_key)
        if mode != "build":
            out.edits = 2                                   # the reviewer changed files
        return out
    fn = er.make_agent_fn(q, iss, providers=providers, workspace=lambda c, r: {},
                          run_agent=editing_reviewer, push=lambda *a: pushed.append(a) or push(*a))
    b = q.claim("a", "openai", "openai/m", task=plan.task, reserve_usd=0.05)
    res = fn(b, lambda: b)
    q.complete(b, res["outcome"], spent_usd=res["spent_usd"], branch=res["branch"], head_sha=res["head_sha"])
    built = q.subtasks(plan.task)[0]["head_sha"]
    r = q.claim("r", "anthropic", "anthropic/m", task=plan.task, reserve_usd=0.05)
    res = fn(r, lambda: r)
    assert res["outcome"] == er.REJECT and len(pushed) == 1          # only the build pushed
    assert res["head_sha"] == built
