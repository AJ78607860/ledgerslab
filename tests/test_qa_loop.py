"""The hands-off QA loop (AJ, 23 Dec 2026): every pull request into staging is
picked up when its CI finishes, a review goes straight on to a fix in the same
pass, more companies keep the loop going, a person is asked only with a reason,
and an optional merge into staging (never main) once QA passes."""
import re
from pathlib import Path

import pytest

from runtime.budget import BudgetPolicy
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
    policy = BudgetPolicy(weekly_usd=10.0)          # the real policy: a fake one hides new fields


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


def test_qa_never_merges_and_the_workflow_has_no_merge_setting():
    text = WORKFLOW.read_text()
    assert "LEDGERSLAB_QA_AUTOMERGE" not in text
    assert "LEDGERSLAB_QA_MODELS: ${{ vars.LEDGERSLAB_QA_MODELS }}" in text
    assert not hasattr(qa, "automerge") and not hasattr(qa.Context, "automerge")
    import inspect
    assert "/merge" not in inspect.getsource(qa)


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
    assert gh.labels() == ["needs-human", "qa:last-review-passed"]
    assert not any("labels/needs-human" in rel for _m, rel in gh.label_log)


# ---------------------------------- QA round 3 on #249 (R3-F1..R3-F5)

def test_r3f3_two_failed_fixers_never_exceed_the_cap_and_show_needs_human_with_a_reason():
    gh = StatusGH([pr()])
    c = status_ctx(gh, [Model("anthropic"), Model("deepseek"), Model("x-ai", [CHANGES])], fixer_kw={"tests": False})
    c.chain, c.fix_fallbacks = qa.MAX_CHAIN, 5
    calls = []
    real = qa.step

    def counting(ctx_, pr_):
        calls.append(1)
        return real(ctx_, pr_)
    mp = pytest.MonkeyPatch()
    mp.setattr(qa, "step", counting)
    try:
        qa.run(c)            # review (changes), fixer 1 fails, fixer 2 fails: nobody left
    finally:
        mp.undo()
    assert len(calls) <= 1 + qa.MAX_CHAIN
    assert "qa:needs-human" in gh.labels() and "| Why |" in gh.blocks()[-1]
    kinds = [r["kind"] for r in qa.records(gh, 7, LOGIN, SECRET)]
    assert kinds.count("fix") == 2 and kinds[-1] == "stop"


def test_r4f3_docs_say_eligible_companies_try_across_passes_within_the_cap():
    from pathlib import Path
    doc = Path(__file__).resolve().parents[1].joinpath("docs/quadrahelm-qa.md").read_text()
    assert "across successive passes" in doc and "may fix in the same pass" not in doc


# ---------------------------- independent review of a202273 on #249, finding 1

def test_every_vendor_qa_may_choose_is_recognised_as_an_author():
    from runtime.pilot_spend import VENDORS
    assert set(qa.AUTHOR_NAMES) == set(VENDORS) == {v for _, v in qa.BRANCH_VENDORS}
    for vendor, names in qa.AUTHOR_NAMES.items():
        for name in names:
            assert qa.named_vendors(f"co-authored-by: {name}-4 <bot@example.com>") == {vendor}
    assert qa.named_vendors("co-authored-by: sam <sam@googlemail.com>") == set()


def test_a_co_author_never_reviews_its_own_work():
    commits = [{"commit": {"message": "x\n\nCo-Authored-By: DeepSeek V4 <bot@deepseek.com>"}}]
    gh = StatusGH([pr(branch="claude/feature")], commits=commits)
    deepseek, xai = Model("deepseek", [PASS]), Model("x-ai", [PASS])
    out = qa.run(status_ctx(gh, [deepseek, Model("anthropic"), xai]))
    assert out[0]["vendor"] == "x-ai" and deepseek.calls == []


def test_a_model_that_commits_under_its_own_name_is_an_author_without_a_trailer():
    commits = [{"commit": {"message": "x", "author": {"name": "Codex", "email": "a@b.c"}}}]
    gh = StatusGH([pr(branch="claude/feature")], commits=commits)
    openai, xai = Model("openai", [PASS]), Model("x-ai", [PASS])
    out = qa.run(status_ctx(gh, [openai, xai]))
    assert out[0]["vendor"] == "x-ai" and openai.calls == []


def test_an_unrecognised_co_author_keeps_a_pass_advisory():
    commits = [{"commit": {"message": "x\n\nCo-Authored-By: Mystery Agent <m@example.com>"}}]
    gh = StatusGH([pr(branch="claude/feature")], commits=commits)
    out = qa.run(status_ctx(gh, [Model("openai", [PASS])]))
    assert out[0]["status"] == "a person decides (authorship unknown)"
    assert "qa:last-review-passed" not in gh.labels()
