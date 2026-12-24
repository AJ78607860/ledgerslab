"""The hands-off QA loop (AJ, 23 Dec 2026): every pull request into staging is
picked up when its CI finishes, a review goes straight on to a fix in the same
pass, more companies keep the loop going, a person is asked only with a reason,
and an optional merge into staging (never main) once QA passes."""
import re
from pathlib import Path

import pytest

from runtime import pilot_spend, pr_status, qa
from tests import test_qa
from runtime.providers import ProviderError
from tests.test_pr_status import StatusGH
from tests.test_qa import CHANGES, GH, HEAD1, HEAD2, LOGIN, PASS, RESOLVED, SECRET, Model, paid, pr

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ledgerslab.yml"


def ctx(gh, providers, **kw):
    """The live command's settings: a pass carries a pull request on (MAX_CHAIN)."""
    c = test_qa.ctx(gh, providers, **kw)
    c.chain = qa.MAX_CHAIN
    return c


def status_ctx(gh, providers, **kw):
    c = ctx(gh, providers, **kw)
    c.publish_status = True
    return c


def _qa_job_condition() -> str:
    text = WORKFLOW.read_text()
    job = text[text.index("\n  qa:\n"):]
    return job[job.index("if: >-"):job.index("runs-on:")]


# --------------------------------------------- 1. every pull request, at once

def test_qa_wakes_on_ci_for_every_pull_request_branch_not_only_agent_tasks():
    cond = _qa_job_condition()
    assert "github.event.workflow_run.event == 'pull_request'" in cond
    assert "head_branch" not in cond and "agent/issue-" not in cond


def test_qa_reads_every_open_pull_request_into_staging_whatever_its_branch():
    gh = GH([pr(7, branch="claude/feature"), pr(8, branch="codex/other"), pr(9, branch="someone/thing")])
    out = qa.run(ctx(gh, [Model("anthropic"), Model("x-ai", [PASS] * 3), Model("openai", [PASS] * 3)]))
    assert [o["pr"] for o in out] == [7, 8, 9]
    assert all("not reviewed" not in o["status"] and not o["status"].startswith("deferred") for o in out)


def test_a_review_with_changes_goes_straight_on_to_a_fix_in_the_same_pass():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")])
    out = qa.run(c)
    assert out[0]["status"] == "fix pushed"
    assert paid(gh) == ["review", "fix"]
    assert c.made["fixer_vendor"] != "x-ai"


def test_a_pushed_fix_is_reviewed_again_on_the_next_run_for_its_new_head():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES, RESOLVED]), Model("openai", [PASS])])
    qa.run(c)                                   # review (changes) and fix, one pass
    gh.prs[7]["head"]["sha"] = HEAD2            # the fix's commit; its CI finishing wakes QA
    out = qa.run(c)
    heads = [r["head"] for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "review"]
    assert heads == [HEAD1, HEAD2]
    assert out[0]["status"].startswith(("reviewed", "signed off"))


def test_a_pass_after_fixes_goes_straight_on_to_the_sign_off():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES, RESOLVED]), Model("openai", [PASS])])
    qa.run(c)
    gh.prs[7]["head"]["sha"] = HEAD2
    out = qa.run(c)
    kinds = [r["kind"] for r in qa.records(gh, 7, LOGIN, SECRET) if r.get("head") == HEAD2
             and r["kind"] in ("review", "signoff")]
    assert kinds == ["review", "signoff"] and out[0]["status"] == "signed off: qa:pass"


def test_chaining_is_bounded_and_still_stops_at_the_limit():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES], cost=3.0), Model("openai")])
    out = qa.run(c)
    assert out[0]["status"].startswith("a person decides")      # no fix: the limit is reached
    assert "fix" not in paid(gh)


# ------------------------------------- 2. more companies, and a clear reason

class _Budget:
    policy = type("P", (), {"weekly_cap": 10.0})()


def _env(**kw):
    return {"LEDGERSLAB_PILOT_OPENROUTER_KEY": "k", "LEDGERSLAB_PILOT_KEY_LABEL": "label",
            "LEDGERSLAB_PILOT_MODELS": "openai/a,anthropic/b,x-ai/c", **kw}


def _validate(env, **kw):
    """Run the model-list checks only: stop at the first network call."""
    class Stop(Exception):
        pass

    def boom(*a, **k):
        raise Stop
    with pytest.raises((Stop, ProviderError)) as info:
        pilot_spend.pilot_providers(env, _Budget(), transport=boom, **kw)
    return info.value


def test_qa_may_use_its_own_longer_model_list_without_touching_the_agents_list():
    env = _env(LEDGERSLAB_QA_MODELS="openai/a,anthropic/b,x-ai/c,deepseek/d")
    assert not isinstance(_validate(env, qa=True), ProviderError)       # four vendors: accepted for QA
    assert isinstance(_validate(env), ProviderError) is False            # the agents still read their three
    assert env["LEDGERSLAB_PILOT_MODELS"] == "openai/a,anthropic/b,x-ai/c"


@pytest.mark.parametrize("models", ["openai/a,anthropic/b",                       # too few
                                    "openai/a,openai/b,x-ai/c,deepseek/d",        # a company twice
                                    "openai/a,anthropic/b,x-ai/c,madeup/d",       # unknown company
                                    ",".join(f"{v}/m" for v in pilot_spend.VENDORS) + ",openai/z"])  # > 8
def test_qa_model_lists_must_be_distinct_known_companies(models):
    assert isinstance(_validate(_env(LEDGERSLAB_QA_MODELS=models), qa=True), ProviderError)


def test_without_a_qa_list_qa_uses_the_agents_three():
    assert not isinstance(_validate(_env(), qa=True), ProviderError)


def test_a_fourth_company_fixes_when_three_are_used_up():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("deepseek"), Model("openai")],
            fixer_kw={"tests": False})
    c.fix_fallbacks, c.chain = len(c.providers) - 2, qa.MAX_CHAIN
    qa.run(c)                    # review, then two fixers within the one cap...
    qa.run(c)                    # ...and the next pass carries on with the third
    fixers = [r.get("fixer_vendor") for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "fix"]
    assert len(set(fixers)) == 3 and "x-ai" not in fixers


def test_when_every_company_is_used_up_a_person_decides_with_the_reason_shown():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")], fixer_kw={"tests": False})
    c.fix_fallbacks = 3
    for _ in range(2):
        qa.run(c)
    assert "qa:needs-human" in gh.labels()
    block = gh.blocks()[-1]
    assert "| Why |" in block and "LEDGERSLAB_QA_MODELS" in block


def test_reasons_are_given_for_each_way_qa_hands_over():
    for key in ("no fixer", "no vendor", "rounds", "limit"):
        assert pr_status.reason({"status": f"a person decides ({key})"}) == pr_status.REASONS[key]
    assert pr_status.reason({"status": "reviewed: qa:changes"}) is None


# -------------------------------------------- 3. optional merge into staging

RULE = {"type": "pull_request", "ruleset_id": 5,
        "parameters": {"required_approving_review_count": 1, "require_last_push_approval": True}}


class MergeGH(StatusGH):
    def __init__(self, prs, mergeable=True, boundary=True, **kw):
        super().__init__(prs, **kw)
        self.merges = []
        self.boundary = boundary
        for p in prs:
            p.setdefault("mergeable", mergeable)

    def get(self, url):
        path = url.split("?")[0]
        if "/rules/branches/" in path:
            return [RULE] if self.boundary else []
        if path.endswith("/rulesets/5"):
            return {"enforcement": "active", "current_user_can_bypass": "never"}
        return super().get(url)

    def write(self, method, rel, body):
        if method == "POST" and rel == "/merges":
            self.merges.append((body["base"], body["head"]))
            return {"sha": "m" * 40}
        return super().write(method, rel, body)


def _merge_ctx(gh, providers=None):
    # anthropic built it; x-ai reviews (pass, after a fix so a sign-off is due) and
    # openai signs off: two independent signed passes.
    c = status_ctx(gh, providers or [Model("anthropic"), Model("x-ai", [PASS]), Model("openai", [PASS])])
    c.automerge = True
    return c


@pytest.mark.parametrize("value,on", [("staging", True), (" staging ", False), ("staging\n", False), ("", False), ("on", False),
                                      ("main", False), ("true", False), ("Staging", False)])
def test_automerge_is_off_unless_set_to_exactly_staging(value, on):
    assert qa.automerge_enabled({"LEDGERSLAB_QA_AUTOMERGE": value}) is on
    assert qa.automerge_enabled({}) is False


def _two_passes(gh):
    _signed(gh, {"kind": "review", "round": 1, "verdict": "pass", "qa_vendor": "x-ai", "head": HEAD1,
                 "authors": ["anthropic"], "needs_signoff": True, "at": 1.0, "cost_usd": 0.01},
            {"kind": "signoff", "verdict": "pass", "qa_vendor": "openai", "head": HEAD1, "at": 2.0, "cost_usd": 0.01})


def test_a_qa_pass_with_green_ci_is_merged_into_staging_pinned_to_its_head():
    gh = MergeGH([pr()])
    _two_passes(gh)                              # a review and a third vendor's sign-off on HEAD1
    out = qa.run(_merge_ctx(gh))
    assert gh.merges == [("staging", HEAD1)]
    assert any(o.get("status") == "merged into staging" for o in out)


def test_automerge_is_off_by_default():
    gh = MergeGH([pr()])
    c = _merge_ctx(gh)
    c.automerge = False
    qa.run(c)
    assert gh.merges == []


@pytest.mark.parametrize("change", ["needs-human", "unmergeable", "moved", "ci", "draft"])
def test_no_merge_unless_every_condition_holds(change):
    gh = MergeGH([pr()])
    _two_passes(gh)
    c = _merge_ctx(gh)
    qa.run(c)                                   # QA passes and merges in the normal case...
    assert gh.merges                            # (so each broken condition below is what stops it)
    gh.merges.clear()
    # ...now the same pull request, already passed, with one condition broken.
    p = gh.prs[7]
    if change == "needs-human":
        p["labels"] = [{"name": "needs-human"}]
    elif change == "unmergeable":
        p["mergeable"] = None
    elif change == "ci":
        gh.ci = "failed"
    elif change == "draft":
        p["draft"] = True
    res = {"status": "approved"}
    if change == "moved":
        res_pr = dict(p, head=dict(p["head"], sha=HEAD2))
        assert qa.automerge(c, res_pr, res) is None
    else:
        assert qa.automerge(c, p, res) is None
    assert gh.merges == []
    assert c.events[-1]["automerge"] == "not merged"


def test_no_merge_without_qas_signed_pass_on_that_exact_head():
    gh = MergeGH([pr()])
    c = _merge_ctx(gh)
    assert qa.automerge(c, gh.prs[7], {"status": "approved"}) is None    # nothing signed yet
    assert gh.merges == [] and c.events[-1]["why"] == "no signed qa:pass on this head"


def test_changes_or_a_person_deciding_never_merge():
    gh = MergeGH([pr()])
    c = _merge_ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")])
    qa.run(c)
    assert gh.merges == []


def test_never_merges_into_main():
    gh = MergeGH([dict(pr(), base={"ref": "main"})])
    c = _merge_ctx(gh)
    qa.run(c, base="main")
    assert gh.merges == []
    assert qa.automerge(c, gh.prs[7], {"status": "approved"}) is None


def test_a_refused_merge_is_left_for_a_person_and_does_not_break_qa():
    class Refusing(MergeGH):
        def write(self, method, rel, body):
            if method == "POST" and rel == "/merges":
                raise RuntimeError("409 merge conflict")
            return super().write(method, rel, body)
    gh = Refusing([pr()])
    _two_passes(gh)
    c = _merge_ctx(gh)
    out = qa.run(c)
    assert out[0]["status"] == "signed off: qa:pass"
    assert c.events[-1]["why"].startswith("merge refused")


def test_the_workflow_passes_the_new_settings_and_never_sets_them():
    text = WORKFLOW.read_text()
    assert "LEDGERSLAB_QA_AUTOMERGE: ${{ vars.LEDGERSLAB_QA_AUTOMERGE }}" in text
    assert "LEDGERSLAB_QA_MODELS: ${{ vars.LEDGERSLAB_QA_MODELS }}" in text
    assert not re.search(r"LEDGERSLAB_QA_AUTOMERGE:\s*staging", text)


def test_one_pass_takes_at_most_max_chain_extra_steps(monkeypatch):
    calls = []

    def fake_step(ctx, pr):
        calls.append(1)
        return {"pr": 7, "status": "reviewed: qa:changes"}
    monkeypatch.setattr(qa, "step", fake_step)
    c = ctx(GH([pr()]), [Model("anthropic")])
    qa._advance(c, pr())
    assert len(calls) == 1 + qa.MAX_CHAIN


# ---------------------------------- QA round 1 on #249 (R1-F1, R1-F2, R1-F7)

def _signed(gh, *recs):
    for rec in recs:
        gh.comments.setdefault(7, []).append({"id": 800 + len(gh.comments.get(7, [])), "user": {"login": LOGIN},
                                              "body": qa.note_comment("r", "x", SECRET,
                                                                      {"repo": gh.repo.lower(), "pr": 7, **rec})})


def test_r1f1_one_signed_pass_is_not_enough_to_merge():
    gh = MergeGH([pr()])
    c = _merge_ctx(gh)
    _signed(gh, {"kind": "review", "round": 1, "verdict": "pass", "qa_vendor": "x-ai", "head": HEAD1,
                 "authors": ["anthropic"], "at": 1.0, "cost_usd": 0.01})
    assert qa.signed_pass(qa.records(gh, 7, LOGIN, SECRET), HEAD1)          # QA's own approval...
    assert qa.automerge(c, gh.prs[7], {"status": "approved"}) is None        # ...is one review, not two
    assert gh.merges == [] and c.events[-1]["why"].startswith("fewer than two independent")


def test_r1f1_two_independent_passes_on_the_exact_head_merge():
    gh = MergeGH([pr()])
    c = _merge_ctx(gh)
    _signed(gh, {"kind": "review", "round": 1, "verdict": "pass", "qa_vendor": "x-ai", "head": HEAD1,
                 "authors": ["anthropic"], "needs_signoff": True, "at": 1.0, "cost_usd": 0.01},
            {"kind": "signoff", "verdict": "pass", "qa_vendor": "openai", "head": HEAD1, "at": 2.0, "cost_usd": 0.01})
    assert qa.automerge(c, gh.prs[7], {"status": "signed off: qa:pass"})
    assert gh.merges == [("staging", HEAD1)]


def test_r1f1_an_authors_own_pass_never_counts():
    hist = [{"kind": "review", "verdict": "pass", "qa_vendor": "anthropic", "head": HEAD1, "authors": ["anthropic"]},
            {"kind": "signoff", "verdict": "pass", "qa_vendor": "openai", "head": HEAD1}]
    assert not qa.two_independent_passes(hist, HEAD1)


def test_r1f7_chaining_and_fixer_fallbacks_share_one_cap(monkeypatch):
    seq = iter(["reviewed: qa:changes", "fix failed", "fix failed", "fix failed",
                "reviewed: qa:changes", "fix failed", "fix failed", "fix failed"])
    calls = []

    def fake_step(ctx, pr):
        calls.append(1)
        return {"pr": 7, "status": next(seq)}
    monkeypatch.setattr(qa, "step", fake_step)
    c = ctx(GH([pr()]), [Model("anthropic")])
    c.fix_fallbacks = 2
    monkeypatch.setattr(qa, "fixer_left", lambda ctx, pr: True)
    qa._advance(c, pr())
    assert len(calls) - 1 <= c.chain


# ---------------------------------- QA round 2 on #249 (R2-F1..R2-F5)

def test_r2f1_the_merge_destination_is_fixed_in_the_request_even_if_retargeted():
    """The PR is retargeted to main after QA's checks: the merge still goes
    only into staging, because the destination is in the request itself."""
    class Retarget(MergeGH):
        def write(self, method, rel, body):
            if method == "POST" and rel == "/merges":
                self.prs[7]["base"] = {"ref": "main"}      # retargeted between check and merge
            return super().write(method, rel, body)
    gh = Retarget([pr()])
    c = _merge_ctx(gh)
    _two_passes(gh)
    assert qa.automerge(c, gh.prs[7], {"status": "signed off: qa:pass"})
    assert gh.merges == [("staging", HEAD1)]


def test_r2f1_the_write_client_allows_merges_only_of_an_exact_head_into_its_base():
    from runtime.github_app import AppAuthError, WriteClient
    w = WriteClient("t", {}, None, "AJ78607860/ledgerslab", bot_login="x[bot]")
    w._send = lambda *a, **k: {}
    sent = []
    w.transport = lambda method, url, headers, data, timeout: (sent.append(url) or (201, b"{}"))
    with pytest.raises(AppAuthError):                  # no merge base: no merges at all
        w.write("POST", "/merges", {"base": "staging", "head": HEAD1})
    w.merge_base = "staging"
    for bad in ({"base": "main", "head": HEAD1}, {"base": "staging", "head": "agent/issue-1"},
                {"base": "staging", "head": HEAD1, "extra": 1}):
        with pytest.raises(AppAuthError):
            w.write("POST", "/merges", bad)
    w.write("POST", "/merges", {"base": "staging", "head": HEAD1})
    assert len(sent) == 1


def test_r2f2_review_then_failed_fixes_never_exceed_max_chain_extra_steps(monkeypatch):
    seq = iter(["reviewed: qa:changes", "fix failed", "fix failed", "fix failed", "fix failed"])
    calls = []

    def fake_step(ctx, pr):
        calls.append(1)
        return {"pr": 7, "status": next(seq)}
    monkeypatch.setattr(qa, "step", fake_step)
    monkeypatch.setattr(qa, "fixer_left", lambda ctx, pr: True)
    c = ctx(GH([pr()]), [Model("anthropic")])
    c.chain, c.fix_fallbacks = qa.MAX_CHAIN, 5
    qa._advance(c, pr())
    assert len(calls) == 1 + qa.MAX_CHAIN


def test_r2f3_when_the_last_fixer_fails_needs_human_shows_in_the_same_pass():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")], fixer_kw={"tests": False})
    c.chain, c.fix_fallbacks = qa.MAX_CHAIN, 1
    qa.run(c)
    assert "qa:needs-human" in gh.labels()
    assert "| Why |" in gh.blocks()[-1]


def test_r2f4_qa_never_adds_or_removes_a_persons_needs_human():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("x-ai"), Model("openai")])
    pr_status.publish(c, gh.prs[7], {"status": "a person decides (limit)", "evaluated": HEAD1})
    assert gh.labels() == ["qa:needs-human"]
    gh.prs[7]["labels"].append({"name": "needs-human"})          # a person's hold, added any time
    gh.prs[7]["head"]["sha"] = HEAD2
    pr_status.publish(c, gh.prs[7], {"status": "approved", "evaluated": HEAD2})
    assert gh.labels() == ["needs-human", "qa:pass"]
    assert not any("labels/needs-human" in rel for _m, rel in gh.label_log)


def test_r2f5_a_refused_merge_is_not_retried_on_the_same_head():
    class Refusing(MergeGH):
        tries = 0

        def write(self, method, rel, body):
            if method == "POST" and rel == "/merges":
                Refusing.tries += 1
                raise RuntimeError("409 merge conflict")
            return super().write(method, rel, body)
    gh = Refusing([pr()])
    _two_passes(gh)
    c = _merge_ctx(gh)
    assert qa.automerge(c, gh.prs[7], {"status": "signed off: qa:pass"}) is None
    assert qa.automerge(c, gh.prs[7], {"status": "signed off: qa:pass"}) is None
    assert Refusing.tries == 1
    assert c.events[-1]["why"] == "a refused merge on this head waits for a person"
