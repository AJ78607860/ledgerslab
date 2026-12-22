"""#193: stop paying a route that sent no usable answer (incident #182, 20 Dec 2026).

On #182 google failed review:1 three times on one head, each attempt ending
"the model kept sending empty replies". The stage went to anthropic, then the red
team went back to google at the same head for three more failed, paid attempts:
six failures, about $1.43, and no red-team verdict. These tests replay that offline
(no network, no paid calls) and pin the rule: after one signed terminal empty or
unreadable failure, the same vendor is not paid again for the same head in that
round. The work goes to an authorised independent vendor if one is left and
affordable; otherwise the task pauses, before any spend, with the exact reason.
"""
from __future__ import annotations

import sys
from dataclasses import replace

import pytest

from runtime.budget import Budget
from runtime.github_app import AppAuthError
from runtime.handover import MAX_REASSIGNS, Handover, Journal, task_digest
from runtime.live_pilot import STAGING, PilotRunner, advance_pilot
from runtime.store import Store
from tests.test_autonomous import Scripted
from tests.test_caliber_agent import LOGIN, REPO, remote, team  # noqa: F401
from tests.test_live_pilot import AUTHOR, PROJECT, SECRET
from tests.test_recovery import _passed_stage, _staging

EMPTY = "the model kept sending empty replies; 6 unreadable replies"
H1, H2 = "1" * 40, "2" * 40


def _attempt(stage, vendor, head, n, outcome="failed", **extra):
    start = {"action": "start", "stage": stage, "head": head, "attempt": n,
             "vendor": vendor, "peer": f"peer-{vendor}"}
    return [start, {**start, "action": outcome, **extra}]


def _built(vendor="a", head=H1):
    records = _passed_stage("ready", vendor, None)
    records[1]["result"] = head
    return records


# -- the signed journal ---------------------------------------------------------

def test_one_terminal_empty_failure_stalls_a_review_at_once():
    records = _built() + _attempt("review:1", "b", H1, 1, reason=EMPTY, usd=0.19)
    h = Handover(records)
    assert h.stage_stalled and h.can_reassign() and h.stage_failed_vendor == "b"
    assert h.unresponsive() == {"b"}
    with pytest.raises(AppAuthError, match="no vendor could finish the review stage"):
        h.next_intent("b", "peer-b")          # not paid a second time


def test_one_unreadable_reply_or_a_code_failure_is_not_terminal():
    for reason in ("1 unreadable replies", "the tests failed", "", None,
                   "the model did not finish in 40 steps"):
        h = Handover(_built() + _attempt("review:1", "b", H1, 1, reason=reason))
        assert not h.stage_stalled and h.unresponsive() == set()
        assert h.next_intent("b", "peer-b")["attempt"] == 2
    # A budget stop returns the attempt and is never a route failure.
    h = Handover(_built() + _attempt("review:1", "b", H1, 1, reason=EMPTY, budget=True))
    assert not h.stage_stalled and h.unresponsive() == set()


def test_the_failed_route_is_skipped_by_later_stages_at_the_same_head_only():
    records = _built() + _attempt("review:1", "b", H1, 1, reason=EMPTY)
    records.append(Handover(records).reassign_intent("c"))
    records += _passed_stage("review:1", "c", H1)
    h = Handover(records)
    assert h.stage == "redteam" and h.unresponsive() == {"b"}
    # b is not excluded for independence (it wrote nothing): only unresponsive here.
    assert "b" not in h.excluded("redteam")
    with pytest.raises(AppAuthError, match="sent no usable answer"):
        h.next_intent("b", "peer-b")
    assert h.next_intent("d", "peer-d")["stage"] == "redteam"   # a fourth vendor may attack
    # c reviews and rejects later: a new round and a new head clear the route.
    start = {"action": "start", "stage": "redteam", "head": H1, "attempt": 1,
             "vendor": "d", "peer": "peer-d"}
    attack = {"tests/redteam/test_x.py": "def test_x():\n    assert False\n"}
    records += [start, {**start, "action": "rejected", "findings": "breaks X", "attack": attack}]
    later = Handover(records)
    assert later.round == 1 and later.unresponsive() == set()


def test_old_journals_with_retries_after_a_terminal_failure_still_replay():
    """#182 as signed: three empty review attempts, a hand-on, then three empty
    red-team attempts by the same vendor at the same head."""
    records = _built("openai")
    for n in (1, 2, 3):
        records += _attempt("review:1", "google", H1, n, reason=EMPTY)
    records.append({"action": "reassign", "stage": "review:1", "vendor": "anthropic",
                    "from": "google", "head": H1, "round": 0})
    records += _passed_stage("review:1", "anthropic", H1)
    for n in (1, 2, 3):
        records += _attempt("redteam", "google", H1, n, reason=EMPTY)
    h = Handover(records)
    assert h.stage == "redteam" and h.stage_stalled and h.stage_failed_vendor == "google"
    assert h.unresponsive() == {"google"} and h.can_reassign()
    for vendor in ("google", "openai", "anthropic"):   # silent, builder, improver
        with pytest.raises(AppAuthError):
            h.reassign_intent(vendor)
    assert h.reassign_intent("x-ai")["vendor"] == "x-ai"   # a fourth vendor could take it
    # Duplicated events are refused as before, never double counted.
    with pytest.raises(AppAuthError):
        Handover(records + records[-2:])


def test_a_restart_replays_the_route_decision_from_the_journal_alone():
    records = _built() + _attempt("review:1", "b", H1, 1, reason=EMPTY)
    first, second = Handover(list(records)), Handover(list(records))
    assert first.unresponsive() == second.unresponsive() == {"b"}
    assert first.stage_stalled and second.stage_stalled


def test_a_builder_never_reviews_its_own_work_and_no_stage_is_skipped():
    records = _built("a") + _attempt("review:1", "b", H1, 1, reason=EMPTY)
    h = Handover(records)
    with pytest.raises(AppAuthError):
        h.reassign_intent("a")                 # the builder
    with pytest.raises(AppAuthError):
        h.reassign_intent("b")                 # the unresponsive route
    records.append(h.reassign_intent("c"))
    records += _passed_stage("review:1", "c", H1)
    h = Handover(records)
    assert h.stage == "redteam"                # review passed: the red team still runs
    with pytest.raises(AppAuthError):
        h.next_intent("a", "peer-a")           # an author may not attack


# -- the live runtime, offline (synthetic GitHub, scripted models, no network) --

class Silent(Scripted):
    """A model that sends nothing usable at any stage (reviews and red team alike)."""

    def __call__(self, method, url, headers, body, timeout):
        import json
        self.seen.append((self.vendor, body.decode()))
        data = {"model": self.vendor + "/test-model",
                "choices": [{"message": {"content": ""}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30}}
        return 200, json.dumps(data).encode()


def _incident(remote, monkeypatch, budget_line=None, *, silent=("google",)):  # noqa: F811
    api, gh = _staging(remote)
    if budget_line is not None:
        api.issues[7]["body"] += f"\n\nBudget: ${budget_line}"
    store = Store()
    budget = Budget(store, None, enabled=True, env={})
    providers = team(budget)
    tests, passed = {"action": "run_tests"}, {"action": "verdict", "verdict": "pass",
                                               "summary": "Checked"}
    build = [{"action": "write", "path": "docs/notes.md", "content": "X = 5\n"},
             tests, {"action": "finish", "summary": "Done"}]
    # anthropic builds; google, the first reviewer, sends nothing usable.
    scripts = {"anthropic": build, "google": [], "openai": [tests, passed] * 2}
    seen = []
    for provider in providers:
        kind = Silent if provider.vendor in silent else Scripted
        provider.transport = kind(provider.vendor, provider.vendor != "anthropic",
                                  scripts[provider.vendor], seen)
    monkeypatch.setattr(PilotRunner, "_test_command",
                        lambda *_: f'{sys.executable} -B -c "open(\'docs/notes.md\').read()"')
    digest = task_digest(REPO, api.issues[7])

    def advance():
        return advance_pilot(gh, lambda *, workforce: providers, store, LOGIN,
                             replace(PROJECT, base_branch=STAGING), 7, digest, {AUTHOR}, SECRET,
                             8, 0, allow_local=True, clone_url=str(remote), autonomous=True,
                             sleep=lambda _: None, reserve=lambda usd: True)

    def journal():
        return Journal(gh, 7, digest, LOGIN, SECRET, task=api.issues[7]).read()
    return api, scripts, seen, advance, journal


def _run(advance, limit=12):
    outs = []
    for _ in range(limit):
        try:
            out = advance()
        except AppAuthError as exc:
            outs.append({"error": str(exc)})
            break
        outs.append(out)
        if out.get("merged_to_staging") or out.get("error"):
            break
    return outs


def _attempts(records, vendor, stage=None):
    return [r for r in records if r.get("action") == "start" and r["vendor"] == vendor
            and (stage is None or r["stage"] == stage)]


def _signed_usd(records, vendor):
    """Signed cost of a vendor's settled attempts; None if any is unsigned."""
    settled = [r for r in records if r.get("vendor") == vendor
               and r.get("action") in ("failed", "passed", "rejected")]
    return None if any("usd" not in r for r in settled) else round(sum(r["usd"] for r in settled), 6)


def test_incident_182_three_vendors_pays_the_silent_route_once_then_pauses(remote, monkeypatch):  # noqa: F811
    api, scripts, seen, advance, journal = _incident(remote, monkeypatch)
    outs = _run(advance)
    records = journal()
    # Before #193: three google review attempts, then three more at the red team.
    assert len(_attempts(records, "google")) == 1, [(r["stage"], r["vendor"]) for r in _attempts(records, "google")]
    assert _attempts(records, "google", "redteam") == []
    assert [o["stage_failed"] for o in outs if o.get("stage_failed")] == ["review:1"]
    moved = [(r["stage"], r["from"], r["vendor"]) for r in records if r.get("action") == "reassign"]
    assert moved == [("review:1", "google", "openai")], moved
    assert [r["vendor"] for r in records if r.get("action") == "passed"] == ["anthropic", "openai"]
    error = outs[-1]["error"]
    assert error.startswith("no vendor could finish the red team stage: `google`"), error
    assert "sent no usable answer at the review stage on this change" in error
    assert "no other independent vendor is available" in error
    from runtime.__main__ import pause_class
    assert pause_class({"error": error}) == "stage-stalled"
    # One attempt's calls only, and its cost is the signed one (or unknown, never zero).
    silent = sum(1 for v, _ in seen if v == "google")
    assert 0 < silent <= 10, silent
    usd = _signed_usd(records, "google")
    assert usd is None or usd >= 0
    # The paused task still holds the review that passed; nothing was skipped or approved.
    h = Handover(records)
    assert h.stage == "redteam" and h.redteam_head is None and h.verified_head is None


def test_no_money_left_pauses_before_paying_the_alternative(remote, monkeypatch):  # noqa: F811
    """The independent alternative exists but the task's budget is spent once the
    silent route's attempt is charged: pause, pay nobody else."""
    api, scripts, seen, advance, journal = _incident(remote, monkeypatch, budget_line="5")
    real = Handover.charged_usd
    monkeypatch.setattr(Handover, "charged_usd",
                        property(lambda self: 5.0 if self.unresponsive() else real.fget(self)))
    outs = _run(advance)
    records = journal()
    assert len(_attempts(records, "google")) == 1
    assert _attempts(records, "openai") == []                 # the alternative was never paid
    assert not [r for r in records if r.get("action") == "reassign"]
    error = outs[-1]["error"]
    assert error.startswith("no vendor could finish the review stage: `google`")
    assert error.endswith("(the task's budget is spent)")
    assert sum(1 for v, _ in seen if v == "openai") == 0


def test_a_genuine_rejection_is_not_an_unresponsive_route():
    start = {"action": "start", "stage": "review:1", "head": H1, "attempt": 1,
             "vendor": "b", "peer": "peer-b"}
    h = Handover(_built() + [start, {**start, "action": "rejected", "findings": "X must be 2"}])
    assert h.round == 1 and h.stage == "ready" and h.unresponsive() == set()
    assert not h.stage_stalled


def test_a_route_that_recovers_on_a_new_head_is_used_again():
    records = _built("a", H1) + _attempt("review:1", "b", H1, 1, reason=EMPTY)
    records.append(Handover(records).reassign_intent("c"))
    start = {"action": "start", "stage": "review:1", "head": H1, "attempt": 1,
             "vendor": "c", "peer": "peer-c"}
    records += [start, {**start, "action": "rejected", "findings": "X must be 2"}]
    records += _attempt("ready", "a", H1, 1, outcome="passed", result=H2, tests_passed=True)
    h = Handover(records)
    assert h.head == H2 and h.stage == "review:1" and h.unresponsive() == set()
    assert h.next_intent("b", "peer-b")["head"] == H2  # b may review the new head


def test_unknown_cost_stays_unknown():
    """A failure signed without a cost proves the route failed; it never proves it was free."""
    records = _built() + _attempt("review:1", "b", H1, 1, reason=EMPTY)   # no usd signed
    h = Handover(records)
    assert h.unresponsive() == {"b"}
    with pytest.raises(AppAuthError) as err:
        h.next_intent("b", "peer-b")
    assert "$" not in str(err.value)                      # no amount is invented


def test_three_vendors_refuse_second_handoff_before_another_call(remote, monkeypatch):
    _, _, seen, advance, journal = _incident(remote, monkeypatch, silent=("google", "openai"))
    assert advance()["stage_failed"] == "review:1"
    assert advance()["stage_failed"] == "review:1"
    records = journal()
    assert [(r["from"], r["vendor"]) for r in records if r["action"] == "reassign"] == [
        ("google", "openai")]
    stalled = Handover(records)
    assert MAX_REASSIGNS == 1 and not stalled.can_reassign()
    for vendor in ("anthropic", "google", "openai"):
        with pytest.raises(AppAuthError, match="cannot hand"):
            stalled.reassign_intent(vendor)
    calls = len(seen)
    with pytest.raises(AppAuthError, match="reassignment limit"):
        advance()
    assert len(seen) == calls
    assert journal() == records


def test_silent_reviewer_is_ineligible_for_either_red_team_handoff(monkeypatch):
    monkeypatch.setattr("runtime.handover.MAX_REASSIGNS", 2)
    records = _built() + _attempt("review:1", "b", H1, 1, reason=EMPTY)
    records.append(Handover(records).reassign_intent("c"))
    records += _passed_stage("review:1", "c", H1)
    for failed, replacement in (("d", "e"), ("e", "f")):
        records += _attempt("redteam", failed, H1, 1, reason=EMPTY)
        h = Handover(records)
        assert "b" not in h.excluded("redteam")  # only silence disqualifies b
        with pytest.raises(AppAuthError, match="cannot hand"):
            h.reassign_intent("b")
        records.append(h.reassign_intent(replacement))
    h = Handover(records)
    assert h.unresponsive() == {"b", "d", "e"}
    assert h.next_intent("f", "peer-f")["stage"] == "redteam"


def test_new_head_restores_both_silent_reviewers_and_handoff_allowance(monkeypatch):
    monkeypatch.setattr("runtime.handover.MAX_REASSIGNS", 2)
    records = _built()
    for failed, replacement in (("b", "c"), ("c", "d")):
        records += _attempt("review:1", failed, H1, 1, reason=EMPTY)
        records.append(Handover(records).reassign_intent(replacement))
    assert Handover(records).unresponsive() == {"b", "c"}
    records += _attempt("review:1", "d", H1, 1, outcome="rejected", findings="Fix X")
    records += _attempt("ready", "a", H1, 1, outcome="passed", result=H2, tests_passed=True)
    h = Handover(records)
    assert h.head == H2 and h.unresponsive() == set()
    assert h.reassigned["review:1"] == []
    for vendor in ("b", "c"):
        assert h.next_intent(vendor, f"peer-{vendor}")["head"] == H2
    records += _attempt("review:1", "b", H2, 1, reason=EMPTY)
    assert Handover(records).reassign_intent("c")["head"] == H2
