"""Competing implementations: two vendors build a `compete` task separately,
a third judges each blind, the runtime scores and records both, and only the
winner goes through the normal cycle. Synthetic data only."""
import sys
from dataclasses import replace

import pytest

from runtime.budget import Budget
from runtime.compete import COMPETE_SHARE, Entrant, lane_branch, score
from runtime.github_app import AppAuthError
from runtime.handover import STAGES, Handover, Journal, task_digest
from runtime.live_pilot import STAGING, PilotRunner, advance_pilot, ensure_staging
from runtime.store import READY, REVIEW1, REVIEW2, Store
from tests.test_autonomous import CI_GREEN, Scripted, StagingAPI
from tests.test_caliber_agent import LOGIN, REPO, git, remote, team, writer  # noqa: F401
from tests.test_live_pilot import AUTHOR, PROJECT, SECRET, issue

A, B, C = "a" * 40, "b" * 40, "c" * 40


class CompareAPI(StagingAPI):
    """Adds GitHub's three-dot compare, computed from the fixture repository."""

    def __call__(self, method, url, headers, body, timeout):
        rel = url.split(f"/repos/{REPO}", 1)[-1]
        if method == "GET" and rel.startswith("/compare/"):
            spec = rel[len("/compare/"):]
            files = []
            for line in git("diff", "--numstat", spec, cwd=self.bare).splitlines():
                added, removed, path = line.split("\t")
                if added == "-":  # binary (the fixture's bytecode cache)
                    continue
                files.append({"filename": path, "additions": int(added),
                              "deletions": int(removed)})
            import json
            return 200, json.dumps({"files": files}).encode()
        return super().__call__(method, url, headers, body, timeout)


# -- scoring ---------------------------------------------------------------------

def entrant(**kw):
    base = {"lane": "a", "vendor": "x", "sha": A, "tests_passed": True, "lines": 10,
            "files": 1, "verdict": "passed", "findings": 0, "forfeit": None}
    return {**base, **kw}


def test_tests_review_findings_and_diff_size_decide_the_winner():
    big = entrant(lane="a", vendor="x", lines=40)
    small = entrant(lane="b", vendor="y", lines=10)
    scored = score([big, small])
    assert [e["total"] for e in scored] == [85.0, 100.0]
    assert [e["winner"] for e in scored] == [False, True]
    # Review findings outweigh a smaller diff.
    scored = score([big, entrant(lane="b", vendor="y", lines=10, verdict="rejected", findings=2)])
    assert scored[1]["points"]["review"] == 10 and scored[0]["winner"]
    # Failing tests or an empty change disqualify, whatever else.
    scored = score([entrant(tests_passed=False, lines=1), entrant(lane="b", lines=500)])
    assert scored[0]["disqualified"] == "tests did not pass" and scored[1]["winner"]
    scored = score([entrant(lines=0), entrant(lane="b", forfeit="no build after every attempt")])
    assert not any(e["winner"] for e in scored)


def test_ties_go_to_the_smaller_diff_then_the_first_entrant():
    scored = score([entrant(lane="a"), entrant(lane="b")])
    assert [e["winner"] for e in scored] == [True, False]


# -- signed records --------------------------------------------------------------

def test_lanes_are_isolated_from_each_other_and_from_the_main_journal(remote):  # noqa: F811
    api = StagingAPI(remote)
    gh = writer(api)
    main = Journal(gh, 7, "d" * 64, LOGIN, SECRET)
    lane_a = Journal(gh, 7, "d" * 64, LOGIN, SECRET, lane="a")
    lane_b = Journal(gh, 7, "d" * 64, LOGIN, SECRET, lane="b")
    lane_a.write({"action": "start", "stage": READY, "n": 1})
    lane_b.write({"action": "start", "stage": READY, "n": 2})
    main.write({"action": "start", "stage": READY, "n": 3})
    assert [r["n"] for r in lane_a.read()] == [1]
    assert [r["n"] for r in lane_b.read()] == [2]
    assert [r["n"] for r in main.read()] == [3]


def build(vendor="x", attempt=1, result=A, branch="agent/issue-7-compete-x-1"):
    start = {"action": "start", "stage": READY, "head": None, "attempt": attempt,
             "vendor": vendor, "peer": f"peer-{vendor}", "branch": branch}
    return [start, {**start, "action": "passed", "result": result, "tests_passed": True,
                    "usd": 0.5}]


def judged(head=A, vendor="z", action="passed", **extra):
    start = {"action": "start", "stage": REVIEW2, "head": head, "attempt": 1,
             "vendor": vendor, "peer": f"peer-{vendor}"}
    return [start, {**start, "action": action, "result": head, "tests_passed": True,
                    "usd": 0.25, **extra}]


def test_an_entrant_is_never_judged_by_its_own_builder_and_unsigned_work_is_charged():
    e = Entrant(build() + judged())
    assert (e.state, e.head, e.verdict, e.charged_usd) == ("judged", A, "passed", 0.75)
    with pytest.raises(AppAuthError, match="independence"):
        Entrant(build() + judged(vendor="x"))
    with pytest.raises(AppAuthError):
        Entrant(build() + judged(head=B))
    # Two dead attempts (no signed result) are charged and the third may run.
    dead = [{"action": "start", "stage": READY, "head": None, "attempt": n, "vendor": "x",
             "peer": "peer-x", "branch": lane_branch(7, "x", n)} for n in (1, 2)]
    e = Entrant(dead)
    assert e.state == "build" and e.charged_usd == 1.0
    e = Entrant(dead + build(attempt=3, branch=lane_branch(7, "x", 3)))
    assert e.state == "judge" and e.branch == "agent/issue-7-compete-x-3"
    assert Entrant(dead + [{**dead[0], "attempt": 3, "branch": "b3"}]).state == "forfeit"


def test_the_winner_enters_the_cycle_as_builder_and_the_competition_is_charged():
    decision = {"action": "compete", "stage": READY, "vendor": "y", "peer": "peer-y",
                "result": B, "tests_passed": True, "usd": 2.5, "scores": []}
    h = Handover([decision])
    assert (h.head, h.stage, h.builder, h.touches) == (B, REVIEW1, "y", [("peer-y", "y", READY)])
    assert h.charged_usd == 2.5
    assert "y" in h.builders
    r1 = {"action": "start", "stage": REVIEW1, "head": B, "attempt": 1, "vendor": "x",
          "peer": "peer-x"}
    h = Handover([decision, r1, {**r1, "action": "passed", "result": C, "tests_passed": True,
                                 "usd": 1.0}])
    assert h.stage == STAGES[STAGES.index(REVIEW1) + 1] and h.charged_usd == 3.5
    # The winner cannot review itself, and a competition can only start a task.
    with pytest.raises(AppAuthError):
        Handover([decision, {**r1, "vendor": "y"}])
    with pytest.raises(AppAuthError, match="competition"):
        Handover([decision, decision])
    with pytest.raises(AppAuthError, match="competition"):
        Handover([{**decision, "tests_passed": False}])


def test_task_branches_may_be_created_only_at_an_exact_commit(remote):  # noqa: F811
    gh = writer(StagingAPI(remote))
    with pytest.raises(AppAuthError):
        gh.write("POST", "/git/refs", {"ref": "refs/heads/agent/issue-7", "sha": A})
    gh.merge_base = STAGING
    for ref, sha in (("refs/heads/main", A), ("refs/heads/agent/issue-7", "main"),
                     ("refs/heads/agent/issue-7-x", A), ("refs/tags/agent/issue-7", A)):
        with pytest.raises(AppAuthError):
            gh.write("POST", "/git/refs", {"ref": ref, "sha": sha})


# -- end to end ------------------------------------------------------------------

TESTS = {"action": "run_tests"}
PASSED = {"action": "verdict", "verdict": "pass", "summary": "Checked"}


def write(content):
    return [{"action": "write", "path": "docs/notes.md", "content": content}, TESTS,
            {"action": "finish", "summary": "Done"}]


def setup(remote, monkeypatch, scripts, labels=("compete",)):  # noqa: F811
    api = CompareAPI(remote, checks=CI_GREEN)
    issue(api)["user"]["login"] = "maintainer"
    api.issues[7]["labels"] += [{"name": name} for name in labels]
    gh = writer(api)
    gh.merge_base = STAGING
    ensure_staging(gh, "ledger/core")
    store = Store()
    providers = team(Budget(store, None, enabled=True, env={}))
    api.budget = providers[0].budget
    seen = []
    for provider in providers:
        provider.transport = Scripted(provider.vendor, provider.vendor != "anthropic",
                                      scripts[provider.vendor], seen)
    monkeypatch.setattr(PilotRunner, "_test_command",
                        lambda *_: f'{sys.executable} -B -c "open(\'docs/notes.md\').read()"')

    def advance():
        return advance_pilot(gh, lambda *, workforce: providers, store, LOGIN,
                             replace(PROJECT, base_branch=STAGING), 7,
                             task_digest(REPO, api.issues[7]), {AUTHOR}, SECRET, 8, 0,
                             allow_local=True, clone_url=str(remote), autonomous=True,
                             sleep=lambda _: None, reserve=lambda usd: True)
    return api, advance, seen


def test_two_vendors_compete_the_scores_are_recorded_and_only_the_winner_merges(
        remote, monkeypatch):  # noqa: F811
    # Issue 7: anthropic and google build separately; openai judges both blind.
    scripts = {
        "anthropic": write("X = 1\n" + "Y = 2\n" * 30) + [TESTS, PASSED],  # then reviews
        "google": write("X = 1\n"),
        "openai": [TESTS, {"action": "verdict", "verdict": "reject",
                           "summary": "- Y is unused\n- thirty duplicate lines"},
                   TESTS, PASSED,          # judges google's entrant
                   TESTS, PASSED],         # verifies the winner in the normal cycle
    }
    api, advance, seen = setup(remote, monkeypatch, scripts)
    out = advance()
    assert out["competition_winner"] == "google" and out["merged_to_staging"] is True, out
    assert all(not queue for queue in scripts.values())
    by_vendor = {e["vendor"]: e for e in out["competition"]}
    assert by_vendor["google"]["winner"] and by_vendor["google"]["total"] == 100.0
    assert by_vendor["anthropic"]["verdict"] == "rejected"
    assert by_vendor["anthropic"]["findings"] == 2 and by_vendor["anthropic"]["lines"] == 31
    assert by_vendor["anthropic"]["total"] < 100.0
    # Built separately: neither builder's brief contains the other's change.
    rival = [body for vendor, body in seen if vendor == "google"]
    assert rival and not any("Y = 2" in body for body in rival)
    # Only the winner was opened as a PR and merged; the loser stays unmerged.
    assert [pr["head"]["ref"] for pr in api.prs.values() if pr["base"]["ref"] == STAGING] \
        == ["agent/issue-7"]
    assert git("show", "agent/issue-7:docs/notes.md", cwd=api.bare) == "X = 1"
    assert api.prs[100]["merged_at"]
    loser = lane_branch(7, "anthropic", 1)
    assert "Y = 2" in git("show", f"{loser}:docs/notes.md", cwd=api.bare)
    # Scores are signed in the journal and posted on the issue.
    comments = [c["body"] for c in api.comments[7]]
    assert any("Competing implementations" in c and "(winner)" in c for c in comments)
    # The human is told the later reviews are not fresh opinions.
    assert any("not fresh" in c and "Competing implementations" in c for c in comments)
    assert any(c.startswith("Merged into") and "won a competition" in c for c in comments)
    record = Handover(Journal(writer(api), 7, task_digest(REPO, api.issues[7]), LOGIN,
                              SECRET).read()).competition
    assert record["vendor"] == "google" and len(record["scores"]) == 2
    # The competition is charged to the task, within its share of the budget.
    assert 0 < record["usd"] <= COMPETE_SHARE * out["task_budget_usd"]
    assert out["task_spent_usd"] >= record["usd"]
    # Every call, both entrants' included, is attributed to the parent task, so
    # the task budget and any administrator per-task limit cover them together.
    key = PROJECT.key(7)
    assert api.budget.spent(task=key) == pytest.approx(api.budget.spent())
    assert api.budget.spent(task=key + "~a") == api.budget.spent(task=key + "~b") == 0
    # Both lanes are scoped like the main journal, so a budget raise keeps them
    # too (independent QA of PR #168, finding 3).
    from runtime.handover import task_scope
    from runtime.jarvis import ENVELOPE
    import base64
    import json
    lanes = set()
    for comment in api.comments[7]:
        match = ENVELOPE.fullmatch((comment.get("body") or "").strip())
        if match:
            data = json.loads(base64.urlsafe_b64decode(match.group(1) + "=" * (-len(match.group(1)) % 4)))
            assert data.get("scope") == task_scope(REPO, api.issues[7]), data.get("lane")
            lanes.add(data.get("lane"))
    assert {"a", "b"} <= lanes


def test_without_a_qualifying_entrant_nothing_goes_forward(remote, monkeypatch):  # noqa: F811
    give_up = [{"action": "finish", "summary": "Cannot do it"}]
    scripts = {"anthropic": give_up * 3, "google": give_up * 3, "openai": []}
    api, advance, _ = setup(remote, monkeypatch, scripts)
    with pytest.raises(AppAuthError, match="neither competing implementation"):
        advance()
    assert not api.prs and any("Neither entrant qualified" in c["body"]
                               for c in api.comments[7])


def test_unlabelled_tasks_keep_the_normal_cycle(remote, monkeypatch):  # noqa: F811
    scripts = {"anthropic": write("X = 1\n"), "google": [TESTS, PASSED],
               "openai": [TESTS, PASSED]}
    api, advance, _ = setup(remote, monkeypatch, scripts, labels=())
    out = advance()
    assert out["merged_to_staging"] is True and "competition" not in out
    assert not any("compete" in ref for ref in git("branch", "--list", cwd=api.bare).split())
