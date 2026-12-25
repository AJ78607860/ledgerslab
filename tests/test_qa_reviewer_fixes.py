"""QA fixes what it found (AJ, 25 Dec 2026): "one QA that fixes as well, with a
different LLM". The round's reviewer fixes its own blocking items, never an
author of the change; the next round goes to a vendor that neither wrote nor
fixed it, and that judgement is final (no separate sign-off step)."""
from runtime import qa
from tests import test_qa_loop
from tests.test_qa import CHANGES, GH, HEAD1, HEAD2, LOGIN, PASS, RESOLVED, SECRET, Model, paid, pr


def ctx(gh, providers, **kw):
    return test_qa_loop.ctx(gh, providers, reviewer_fixes=True, **kw)


def test_the_default_is_qa_fixes_what_it_found():
    assert qa.Context(GH([pr()]), LOGIN, SECRET, [], set()).reviewer_fixes is True


def test_the_reviewer_fixes_its_own_findings_in_the_same_pass():
    gh = GH([pr()])                                     # a claude/ branch: anthropic wrote it
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")])
    out = qa.run(c)
    assert out[0]["status"] == "fix pushed" and paid(gh) == ["review", "fix"]
    assert c.made["fixer_vendor"] == "x-ai"             # the reviewer, not the author
    review = next(r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "review")
    assert review["qa_fixes"] is True
    assert "fixes the blocking items now, never the change's author" in "".join(
        c["body"] for c in gh.comments[7])


def test_the_author_never_fixes_even_when_it_is_ranked_first():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("openai", [CHANGES]), Model("x-ai")])
    c.ranking = ["anthropic", "openai", "x-ai"]
    qa.run(c)
    assert c.made["fixer_vendor"] == "openai"


def test_a_vendor_that_neither_wrote_nor_fixed_it_judges_the_fix_and_that_is_final():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai", [RESOLVED])])
    qa.run(c)                                           # x-ai reviews and fixes
    gh.prs[7]["head"]["sha"] = HEAD2
    out = qa.run(c)
    recs = qa.records(gh, 7, LOGIN, SECRET)
    second = [r for r in recs if r["kind"] == "review" and r["head"] == HEAD2]
    assert second and second[-1]["qa_vendor"] == "openai"      # not the fixer, not the author
    assert second[-1]["needs_signoff"] is False
    assert not [r for r in recs if r["kind"] == "signoff"]     # no third step
    assert out[0]["status"] == "reviewed: qa:pass"
    assert qa.step(c, gh.prs[7])["status"] == "approved"


def test_nobody_ever_judges_a_head_they_wrote_or_fixed():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai", [CHANGES]),
                 Model("deepseek", [RESOLVED])])
    qa.run(c)
    gh.prs[7]["head"]["sha"] = HEAD2
    qa.run(c)
    gh.prs[7]["head"]["sha"] = "c" * 40
    qa.run(c)
    recs = qa.records(gh, 7, LOGIN, SECRET)
    writers = {"anthropic"}
    for r in recs:
        if r["kind"] == "review":
            assert r["qa_vendor"] not in writers, r
        if r["kind"] == "fix" and r.get("fixer_vendor"):
            assert r["fixer_vendor"] != "anthropic"
            writers.add(r["fixer_vendor"])


def test_a_failed_reviewer_fix_falls_back_to_another_vendor_never_the_author():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")],
            fixer_kw={"status": "failed"})
    c.fix_fallbacks = 1
    qa.run(c)
    fixes = [r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "fix"]
    fixers = [r.get("fixer_vendor") for r in fixes]
    assert fixers[0] == "x-ai" and "anthropic" not in fixers
    assert len(set(fixers)) == len(fixers)            # a vendor that failed is not tried again


def test_the_earlier_flow_stays_available():
    gh = GH([pr()])
    c = test_qa_loop.ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")])
    assert c.reviewer_fixes is False
    qa.run(c)
    assert c.made["fixer_vendor"] != "x-ai"


# ---- Grok review of d2cd95e: unknown authorship, multi-author, restarts, transition

def test_unknown_authorship_is_never_fixed_automatically():
    gh = GH([pr(branch="feature/mystery")])                  # no vendor prefix, no trailers
    c = ctx(gh, [Model("x-ai", [CHANGES]), Model("openai"), Model("deepseek")])
    out = qa.run(c)
    assert "agent" not in c.made                             # no fixer was ever started
    assert not [r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "fix"]
    assert "a person decides" in out[0]["status"]
    assert any("not known" in x["body"] for x in gh.comments[7])
    assert qa.fixer_left(c, gh.prs[7]) is False


def test_an_unrecognised_co_author_alongside_a_known_one_is_still_unknown():
    commits = [{"commit": {"message": "x\n\nCo-Authored-By: Claude <noreply@anthropic.com>"}},
               {"commit": {"message": "y\n\nCo-authored-by: Someone <someone@example.com>"}}]
    gh = GH([pr(branch="feature/x")], commits=commits)
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")])
    qa.run(c)
    review = next(r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "review")
    if review["authors_known"] is False:
        assert "agent" not in c.made
    else:                                                    # recognised authors only: they never fix
        assert c.made.get("fixer_vendor") not in review["authors"]


def test_no_author_of_a_multi_author_change_ever_fixes():
    commits = [{"commit": {"message": "x\n\nCo-Authored-By: Claude <noreply@anthropic.com>"}},
               {"commit": {"message": "y\n\nCo-authored-by: Codex <codex@openai.com>"}}]
    gh = GH([pr(branch="feature/x")], commits=commits)
    c = ctx(gh, [Model("anthropic"), Model("openai"), Model("x-ai", [CHANGES]), Model("deepseek")])
    c.ranking = ["anthropic", "openai", "x-ai", "deepseek"]
    qa.run(c)
    assert c.made["fixer_vendor"] == "x-ai"


def test_a_restart_remembers_who_fixed_from_the_signed_history():
    gh = GH([pr()])
    first = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai", [PASS])])
    qa.run(first)                                            # x-ai reviews and fixes
    gh.prs[7]["head"]["sha"] = HEAD2
    fresh = ctx(gh, [Model("anthropic"), Model("x-ai", [PASS]), Model("openai", [PASS])])
    fresh.ranking = ["x-ai", "openai"]                       # x-ai first, but it fixed: excluded
    qa.run(fresh)
    second = [r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "review" and r["head"] == HEAD2]
    assert second[-1]["qa_vendor"] == "openai"


def test_when_every_independent_judge_is_used_up_a_person_decides():
    gh = GH([pr()])
    c = ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES])])
    qa.run(c)                                                # x-ai reviews and fixes
    gh.prs[7]["head"]["sha"] = HEAD2
    out = qa.run(c)                                          # nobody left who neither wrote nor fixed it
    assert not [r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "review" and r["head"] == HEAD2]
    assert "person" in out[0]["status"]


def test_a_fix_from_the_earlier_flow_still_gets_a_third_vendor_sign_off():
    gh = GH([pr()])
    old = test_qa_loop.ctx(gh, [Model("anthropic"), Model("x-ai", [CHANGES]), Model("openai")])
    qa.run(old)                                              # earlier flow: a different vendor fixed
    gh.prs[7]["head"]["sha"] = HEAD2
    new = ctx(gh, [Model("anthropic"), Model("x-ai", [RESOLVED]), Model("openai"), Model("deepseek", [PASS])])
    qa.run(new)
    review = [r for r in qa.records(gh, 7, LOGIN, SECRET) if r["kind"] == "review" and r["head"] == HEAD2][-1]
    assert review["verdict"] == "pass" and review["needs_signoff"] is True
