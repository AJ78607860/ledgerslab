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
        return types.SimpleNamespace(cost_usd=self.cost, text="{}", measured=self.cost is not None)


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


def at(claim, row):
    """A fake checkout that is on the commit it was asked for."""
    return {"head": row["head_sha"]}


FAKE = {"workspace": at, "head_of": lambda ws: ws["head"], "replay": lambda ws, clean: ("held", "held")}


def agent_fn(queue, iss, repo, chats, calls, journal=None, **kw):
    run_agent, push, providers = fake_agent(repo, chats, calls, **kw)
    return er.make_agent_fn(queue, iss, providers=providers, run_agent=run_agent, push=push,
                            journal=journal, **FAKE)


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
        out = er.run_lane(q, plan, job["sids"].split(","), fn, TEAM, offline=True)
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
                       journal=journal.append,
                       open_pr=lambda b, h, r: prs.append((b, h)) or 101)
    assert report["pr"] == 101 and len(prs) == 1
    assert report["done"] == 25 and report["unknown_charges"] == 0
    assert report["spent_known_usd"] == pytest.approx(25 * 4 * 0.01)
    signed_authors = journal[-1]                  # who wrote it is signed before the PR opens
    assert signed_authors["action"] == "combined" and signed_authors["head"] == prs[0][1]
    wrote = {r["vendor"] for r in journal[:-1] if r["role"] in (BUILD, REVIEW)}
    assert set(signed_authors["authors"]) == wrote and wrote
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
            worker_loop(q, offline=True, agent_fn=fn, agent=name, vendor=vendor, model=model, task=plan.task,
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
    stats = worker_loop(q, offline=True, agent_fn=agent_fn(q, iss, repo, chats, calls), agent="alive", vendor="anthropic",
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
    stats = worker_loop(q, offline=True, agent_fn=fn, agent="w", vendor="openai", model="openai/m", task="issue#77",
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
            worker_loop(q, offline=True, agent_fn=fn, agent=vendor, vendor=vendor, model=model, task=plan.task,
                        max_claims=1, reserve_usd=reserve)
    rows = q.subtasks(plan.task)
    assert all(r["stage"] == REDTEAM for r in rows)   # built and reviewed, then out of money
    assert all(r["spent_usd"] <= r["budget_usd"] + 1e-9 for r in rows)
    report = er.finish(q, plan, str(repo), "staging", push_branch=lambda b: "x", journal=lambda r: pytest.fail("nothing to sign"),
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
    return {"sid": sid, "stage": DONE, "branch": "b", "head_sha": "a" * 40, "spent_usd": 0.0,
            "unknown_calls": 0, "unknown_usd": 0.0, "touches": touches}


def test_the_merge_job_refuses_self_review_duplicates_and_unknown_parts():
    plan = plan_for(issue(2))
    q = lambda: ElasticQueue(Store(":memory:", clock=Clock()))
    good = [["build", "a", "a/m"], ["review", "b", "b/m"], ["redteam", "c", "c/m"], ["verify", "d", "d/m"]]
    er.import_results(q(), plan, [{"results": [_done("s1", good)]}])
    with pytest.raises(er.ElasticRefused, match="three other vendors"):
        er.import_results(q(), plan, [{"results": [_done("s1", good[:3] + [["verify", "a", "a/m"]])]}])
    with pytest.raises(er.ElasticRefused, match="which model"):    # one model under two names
        er.import_results(q(), plan, [{"results": [_done("s1", good[:3] + [["verify", "d", "a/m"]])]}])
    with pytest.raises(er.ElasticRefused, match="no verified commit"):
        er.import_results(q(), plan, [{"results": [{**_done("s1", good), "head_sha": None}]}])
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
    fn = er.make_agent_fn(q, iss, providers=providers, **FAKE,
                          run_agent=editing_reviewer, push=lambda *a: pushed.append(a) or push(*a))
    b = q.claim("a", "openai", "openai/m", task=plan.task, reserve_usd=0.05)
    res = fn(b, lambda: b)
    q.complete(b, res["outcome"], spent_usd=res["spent_usd"], branch=res["branch"], head_sha=res["head_sha"])
    built = q.subtasks(plan.task)[0]["head_sha"]
    r = q.claim("r", "anthropic", "anthropic/m", task=plan.task, reserve_usd=0.05)
    res = fn(r, lambda: r)
    assert res["outcome"] == er.REJECT and len(pushed) == 1          # only the build pushed
    assert res["head_sha"] == built


# ---- independent review of e5af401 on #251 ---------------------------------

def _built(q, plan, head="a" * 40):
    q.enqueue(plan)
    c = q.claim("b", "openai", "openai/m", task=plan.task, reserve_usd=0.25)
    q.complete(c, PASS, spent_usd=0.01, branch="elastic/issue-77/s1", head_sha=head)


def _check(q, plan, vendor):
    return q.claim("c-" + vendor, vendor, vendor + "/m", task=plan.task, reserve_usd=0.25)


def _says(status, edits=0):
    def run_agent(provider, ws, mode, text, task_key):
        provider.chat("s", [], 100, task_key)
        return types.SimpleNamespace(status=status, tests_passed=True, summary=status, edits=edits)
    return run_agent


def test_a_check_on_another_commit_is_never_credited_and_costs_nothing():
    q, iss = ElasticQueue(Store(":memory:", clock=Clock())), issue(1)
    plan = plan_for(iss)
    _built(q, plan)
    chat = Chat()
    fn = er.make_agent_fn(q, iss, providers=lambda *a: chat, run_agent=_says("pass"),
                          **{**FAKE, "workspace": lambda c, r: {"head": "b" * 40}})
    c = _check(q, plan, "anthropic")
    out = fn(c, lambda: c)
    assert out["outcome"] == ERROR and out["spent_usd"] == 0.0 and chat.calls == 0

    def moves(provider, ws, mode, text, task_key):           # the checkout moves under the check
        ws["head"] = "b" * 40
        return _says("pass")(provider, ws, mode, text, task_key)
    fn = er.make_agent_fn(q, iss, providers=lambda *a: chat, run_agent=moves, **FAKE)
    assert fn(c, lambda: c)["outcome"] == ERROR
    fn = er.make_agent_fn(q, iss, providers=lambda *a: chat, run_agent=_says("pass"), **FAKE)
    out = fn(c, lambda: c)
    assert out["outcome"] == PASS and out["head_sha"] == "a" * 40


def test_detach_checks_out_the_recorded_commit_not_the_branch_tip(repo, tmp_path):
    from runtime.elastic_cli import detach
    from runtime.workspace import Workspace
    git(repo, "checkout", "-q", "-b", "part")
    first = git(repo, "rev-parse", "HEAD")
    (repo / "later.txt").write_text("not checked\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "later")
    git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    ws = Workspace.clone(str(repo), "part", None, [], parent=tmp_path, allow_local=True)
    assert ws.head() != first
    detach(ws, first)
    assert ws.head() == first and not (ws.root / "later.txt").exists()
    with pytest.raises(er.ElasticRefused):
        detach(ws, None)


@pytest.mark.parametrize("code,says,want", [("x = 2\n", "held", PASS), ("x = 1\n", "broken", REJECT),
                                            ("x = 1\n", "held", REJECT)])
def test_the_red_teams_attack_is_replayed_on_the_unchanged_candidate(tmp_path, repo, code, says, want):
    from runtime.redteam import write
    from runtime.workspace import Workspace
    (repo / "mod.py").write_text(code)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "candidate")
    head = git(repo, "rev-parse", "HEAD")
    q, iss = ElasticQueue(Store(":memory:", clock=Clock())), issue(1)
    plan = plan_for(iss)
    _built(q, plan, head)
    r = _check(q, plan, "anthropic")
    q.complete(r, PASS, spent_usd=0.01, head_sha=head)

    def attacks(provider, ws, mode, text, task_key):
        write(ws, "tests/redteam/test_x.py", "def test_x():\n    import mod\n    assert mod.x == 2\n")
        return _says(says, edits=1)(provider, ws, mode, text, task_key)

    def workspace(claim, row):
        return Workspace.clone(str(repo), "staging", None, [], parent=tmp_path, allow_local=True)
    fn = er.make_agent_fn(q, iss, providers=lambda *a: Chat(), workspace=workspace, run_agent=attacks)
    c = _check(q, plan, "x-ai")
    assert c.role == REDTEAM
    out = fn(c, lambda: c)
    assert out["outcome"] == want and out["head_sha"] == head

    def cheats(provider, ws, mode, text, task_key):          # changes the code under test as well
        (ws.root / "mod.py").write_text("x = 2\n# changed\n")
        return attacks(provider, ws, mode, text, task_key)
    fn = er.make_agent_fn(q, iss, providers=lambda *a: Chat(), workspace=workspace, run_agent=cheats)
    out = fn(c, lambda: c)
    assert out["outcome"] == ERROR and "only add new test files" in out["summary"]


def test_a_rejected_parts_builder_is_told_why():
    row = {"sid": "s1", "title": "t", "paths": "[]", "stage": BUILD,
           "last_result": json.dumps({"role": REDTEAM, "outcome": REJECT, "summary": "test_x fails"})}
    assert "rejected at redteam" in er.brief(issue(1), row) and "test_x fails" in er.brief(issue(1), row)
    assert "rejected" not in er.brief(issue(1), {**row, "stage": REVIEW})


def test_an_unmeasured_completion_is_unknown_even_at_zero_and_carries_the_allowance():
    q, iss = ElasticQueue(Store(":memory:", clock=Clock())), issue(1)
    plan = plan_for(iss)
    q.enqueue(plan)

    class Unmeasured(Chat):
        def chat(self, *a, **k):
            return types.SimpleNamespace(cost_usd=0.0, text="{}", measured=False)
    journal = []
    fn = er.make_agent_fn(q, iss, providers=lambda *a: Unmeasured(), run_agent=_says("abandoned"),
                          journal=journal.append, **FAKE)
    worker_loop(q, offline=True, agent_fn=fn, agent="w", vendor="openai", model="openai/m", task=plan.task, max_claims=1,
                reserve_usd=0.4)
    row = er.export(q, plan.task)[0]
    assert row["unknown_calls"] == 1 and row["unknown_usd"] == pytest.approx(0.4)
    assert row["spend_known"] is False and journal[0]["usd"] is None and journal[0]["usd_known"] is False


def test_a_call_the_budget_refused_costs_nothing():
    from runtime.budget import BudgetRefused

    class Refuses:
        def chat(self, *a, **k):
            raise BudgetRefused("per-task budget exhausted")
    p = er.BeatingProvider(Refuses(), lambda: None)
    with pytest.raises(BudgetRefused):
        p.chat("s", [])
    assert p.spent_usd == 0.0


def _cli(monkeypatch, per_task=None, control=None):
    """elastic_cli._providers with fake OpenRouter providers and a real budget."""
    from runtime import elastic_cli, pilot_spend
    from runtime.budget import BudgetPolicy

    class P:
        name = "openrouter"

        def __init__(self, model, budget):
            self.model, self.budget = model, budget

        def verify_cap(self):
            return 100.0

        def chat(self, system, messages, max_tokens, task):
            res = self.budget.reserve(self.name, self.model, "x" * 300, max_tokens, task)
            self.budget.settle(res, 100, max_tokens)
            return types.SimpleNamespace(cost_usd=0.1, text="{}", measured=True)

    def pilot(env, budget, workforce=False):
        budget.control = control
        for _, m in TEAM:
            budget.prices[("openrouter", m)] = (0.0, 100.0)     # $0.10 for 1,000 output tokens
        return [P(m, budget) for _, m in TEAM]
    monkeypatch.setattr(pilot_spend, "pilot_providers", pilot)
    ctx = types.SimpleNamespace(policy=BudgetPolicy(weekly_usd=300, per_task_usd=per_task))
    store = Store(":memory:", clock=Clock())
    return elastic_cli, elastic_cli._providers(ctx, store, 0.25, {"LEDGERSLAB_PAID_CALLS": "enabled"})


def test_every_call_is_held_to_the_claims_own_allowance(monkeypatch):
    from runtime.budget import BudgetRefused
    _, (providers, _, _, ceiling, _) = _cli(monkeypatch)
    assert ceiling is None
    p = providers("openai", "openai/m", "issue#77#s1:build:1", 0.15)
    p.chat("s", [], 1000, "issue#77#s1:build:1")                       # $0.10 of $0.15
    with pytest.raises(BudgetRefused, match="per-task"):
        p.chat("s", [], 1000, "issue#77#s1:build:1")                   # would be $0.20
    other = providers("openai", "openai/m", "issue#77#s2:build:1", 0.25)
    other.chat("s", [], 1000, "issue#77#s2:build:1")                   # another claim, its own allowance
    for cap in (0.26, 0, -1):
        with pytest.raises(er.ElasticRefused):
            providers("openai", "openai/m", "k", cap)


def test_the_administrators_task_limit_covers_the_whole_elastic_task(monkeypatch):
    control = types.SimpleNamespace(state=lambda: (1, {"limits": {"per_task_usd": 3.0}}))
    cli, (_, _, _, ceiling, _) = _cli(monkeypatch, per_task=0.10, control=control)
    assert ceiling == 0.10
    plan = size_team(issue(1, budget=40), task_key="issue#77", slots=5, weekly_remaining_usd=300,
                     ceiling_usd=ceiling)
    assert plan.budget_usd == 0.10 and sum(plan.shares_usd) + plan.integration_usd == pytest.approx(0.10)
    with pytest.raises(er.ElasticRefused, match="no agent can start"):
        er.check_budget(plan, 300)
    assert _cli(monkeypatch, per_task=5.0, control=control)[1][3] == 3.0       # the lower of the two
    plan = size_team(issue(2, budget=40), task_key="issue#77", slots=5, weekly_remaining_usd=300, ceiling_usd=3.0)
    assert plan.budget_usd == 3.0
    cli._check_ceiling(plan.budget_usd, 3.0)
    with pytest.raises(er.ElasticRefused, match="plan it again"):              # lowered after planning
        cli._check_ceiling(plan.budget_usd, 2.0)
    q = ElasticQueue(Store(":memory:", clock=Clock()))
    q.enqueue(plan)
    assert q.budget_usd("issue#77") == 3.0


def test_a_lane_leases_at_the_allowance_its_providers_enforce():
    q, iss = ElasticQueue(Store(":memory:", clock=Clock())), issue(1)
    plan = plan_for(iss)
    er.run_lane(q, plan, ["s1"], lambda c, beat: {"outcome": ERROR, "spent_usd": 0.0}, TEAM, reserve_usd=0.7, offline=True)
    leases = {r[0] for r in q.store.db.execute("SELECT reserve_usd FROM elastic_agents")}
    assert leases == {0.7}


def test_250_r2f1_the_paid_lane_and_pool_pass_the_shared_budget_gate():
    """Both paid entry points hand worker_loop the weekly gate (#250 R2-F1, QH-6)."""
    import inspect
    from runtime import elastic_cli
    src = inspect.getsource(elastic_cli)
    assert src.count("reserve=_weekly_gate(ctx, store, env)") == 2
    assert src.count("budget=budget") >= 2
    assert "offline=True" not in src


def test_a_real_lane_spends_only_through_the_lease_budget(monkeypatch):
    """The provider the runtime builds is re-pointed at the lease's own gate:
    a budget it was given that would allow more cannot be used."""
    from runtime.elastic import LeaseBudget
    _, (providers, team, _, _, budget) = _cli(monkeypatch)
    iss = issue(1)
    plan = plan_for(iss)
    q = ElasticQueue(budget.store)
    seen = []

    def loose(vendor, model, key, cap):
        p = providers(vendor, model, key, cap)
        p.budget = budget                           # no per-claim limit at all
        return p

    def spends(provider, ws, mode, text, task_key):
        seen.append(type(provider.inner.budget))
        for _ in range(5):
            provider.chat("s", [], 1000, "another key")          # $0.10 a call, $0.25 allowed
    fn = er.make_agent_fn(q, iss, providers=loose, run_agent=spends, **FAKE)
    er.run_lane(q, plan, ["s1"], fn, team, budget=budget, reserve_usd=0.25, max_rounds=1)
    row = q.subtasks(plan.task)[0]
    assert set(seen) == {LeaseBudget} and row["unknown_calls"] == 0
    assert row["spent_usd"] == pytest.approx(0.2 * len(seen)) == pytest.approx(budget.spent())


def test_a_lane_the_week_cannot_fund_stops_instead_of_retrying(monkeypatch):
    from runtime.budget import Budget, BudgetPolicy
    q, iss = ElasticQueue(Store(":memory:", clock=Clock())), issue(1)
    poor = Budget(q.store, BudgetPolicy(weekly_usd=0.1), enabled=True, env={})
    out = er.run_lane(q, plan_for(iss), ["s1"], lambda c, lease: pytest.fail("no work"), TEAM, budget=poor)
    assert out["rounds"] == 1 and out["results"][0]["touches"] == [] and out["results"][0]["stage"] == BUILD


def test_the_pool_skips_a_task_that_waits_for_a_person():
    from runtime import elastic_cli as cli
    q = ElasticQueue(Store(":memory:", clock=Clock()), max_attempts=1)
    body = "- a in `x.py`\n- b in `x.py`"
    q.enqueue(size_team({"title": "t", "body": body}, task_key="issue#1", slots=5, weekly_remaining_usd=None))
    q.store.clock.advance(1)
    q.enqueue(plan_for(issue(1)))
    assert cli._next_task(q) == "issue#1"
    q.complete(q.claim("a", "openai", "openai/m", task="issue#1"), ERROR, spent_usd=0.0)
    assert cli._next_task(q) == "issue#77"          # s2 of the first can never start


def test_qa_recognises_the_branch_a_task_is_combined_on():
    from runtime import qa
    from runtime.elastic import integration_branch
    assert qa.ELASTIC_BRANCH.fullmatch(integration_branch("issue#77"))[1] == "77"
    assert er.subtask_branch("issue#77", "s1") != er.subtask_branch("issue-77", "s1")


def test_real_runs_accept_ledgers_lab_under_both_its_names_only(monkeypatch):
    from runtime import elastic_cli as cli, projects
    for name, ok in (("LedgersLabAI/ledgerslab", True), ("AJ78607860/ledgerslab", True), ("someone/ledgerslab", False)):
        monkeypatch.setattr(projects, "dispatch_project", lambda slug, n=name: types.SimpleNamespace(repository=n))
        # An accepted repository goes on to the next check, the weekly budget.
        with pytest.raises(er.ElasticRefused, match="weekly budget" if ok else "restricted to"):
            cli.setup({"LEDGERSLAB_ELASTIC": "on", "LEDGERSLAB_PAID_CALLS": "enabled"})
