"""Raising a paused task's budget keeps its signed journal.

On 19 December 2026 two tasks paused by their budgets (#128 at the final
check, #130 at the red team) were given larger budgets by editing their
`Budget: $N` lines, as the pause told the maintainer to. Both paused again at
once as "unattributed branch or PR": the journal is bound to a digest of the
exact issue text, so the edit hid every signed record, and the runtime saw a
pull request it could not attribute. Without a pull request the same edit
would have hidden the task's earlier spend from its budget instead.

The journal is now scoped to the instructions with the budget amount set
aside: a budget edit keeps the journal; any other edit still starts afresh.
"""
from __future__ import annotations

import sys
from dataclasses import replace

import pytest

from runtime.budget import Budget, BudgetRefused
from runtime.github_app import AppAuthError
from runtime.handover import Handover, Journal, task_digest, task_scope
from runtime.live_pilot import STAGING, PilotRunner, advance_pilot, resume_if_recoverable
from runtime.store import Store
from tests.test_autonomous import Scripted
from tests.test_caliber_agent import LOGIN, REPO, remote, team  # noqa: F401
from tests.test_live_pilot import AUTHOR, PROJECT, SECRET
from tests.test_recovery import _staging

BODY = "Document the pilot checks.\n\nBudget: $3\n"


def _paused_on_budget(remote, monkeypatch):  # noqa: F811
    """A task whose build passed and whose first review the task budget stopped."""
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY
    store = Store()
    budget = Budget(store, None, enabled=True, env={})
    providers = team(budget)
    tests, passed = {"action": "run_tests"}, {"action": "verdict", "verdict": "pass",
                                               "summary": "Checked"}
    scripts = {"anthropic": [{"action": "write", "path": "docs/notes.md", "content": "X = 5\n"},
                             tests, {"action": "finish", "summary": "Done"}],
               "google": [tests, passed], "openai": [tests, passed]}
    for provider in providers:
        provider.transport = Scripted(provider.vendor, provider.vendor != "anthropic",
                                      scripts[provider.vendor], [])
    monkeypatch.setattr(PilotRunner, "_test_command",
                        lambda *_: f'{sys.executable} -B -c "open(\'docs/notes.md\').read()"')
    real = PilotRunner._run_stage

    def out_of_money(self, provider, task, job):
        if job.stage == "ready":
            return real(self, provider, task, job)
        res = budget.reserve(provider.name, provider.model, "x" * 4000, 100, task=job.key)
        budget.settle(res, 1000, 100)
        raise BudgetRefused("per-task budget exhausted")

    def advance():
        # As the autonomous runner does: the digest of the issue as it reads now.
        return advance_pilot(gh, lambda *, workforce: providers, store, LOGIN,
                             replace(PROJECT, base_branch=STAGING), 7,
                             task_digest(REPO, api.issues[7]), {AUTHOR}, SECRET, 8, 0,
                             allow_local=True, clone_url=str(remote), autonomous=True,
                             sleep=lambda _: None, reserve=lambda usd: True)

    monkeypatch.setattr(PilotRunner, "_run_stage", out_of_money)
    with pytest.raises(AppAuthError) as stopped:
        for _ in range(4):
            advance()
    assert str(stopped.value) == "the task budget ran out at the improve stage"
    monkeypatch.setattr(PilotRunner, "_run_stage", real)
    return api, gh, advance


def _signed(api, gh):
    issue = api.issues[7]
    return Journal(gh, 7, task_digest(REPO, issue), LOGIN, SECRET, task=issue).read()


def test_raising_the_budget_resumes_the_paused_stage_and_keeps_the_spend(
        remote, monkeypatch):  # noqa: F811
    api, gh, advance = _paused_on_budget(remote, monkeypatch)
    before = Handover(_signed(api, gh))
    assert before.stage == "review:1" and before.head and before.spent_usd > 0
    # The maintainer raises the budget exactly as the pause says.
    api.issues[7]["body"] = BODY.replace("Budget: $3", "Budget: $15")
    after = Handover(_signed(api, gh))
    # Same signed head, same stage, and the earlier spend still counts.
    assert (after.stage, after.head) == (before.stage, before.head)
    assert after.spent_usd == before.spent_usd
    out = advance()
    while not out.get("merged_to_staging") and not out.get("stage_failed"):
        out = advance()
    assert out.get("merged_to_staging") is True, out
    assert out["task_budget_usd"] == 15.0


def test_any_other_edit_still_starts_a_new_journal(remote, monkeypatch):  # noqa: F811
    api, gh, advance = _paused_on_budget(remote, monkeypatch)
    # Changed instructions are a new task: the old records are not replayed,
    # and the existing pull request is left for a person, as before.
    api.issues[7]["body"] = BODY.replace("Document", "Rewrite").replace("$3", "$15")
    assert Handover(_signed(api, gh)).head is None
    with pytest.raises(AppAuthError, match="unattributed branch or PR"):
        advance()


def test_the_scope_ignores_only_the_budget_amount():
    issue = {"number": 7, "id": 708, "user": {"id": 1}, "title": "T", "body": BODY}
    scope = task_scope(REPO, issue)
    for body in (BODY.replace("$3", "$15"), BODY.replace("$3", "$2.50"),
                 BODY.replace("Budget: $3", "budget: 40")):
        assert task_scope(REPO, {**issue, "body": body}) == scope
        # The approval digest still binds the exact text.
        assert task_digest(REPO, {**issue, "body": body}) != task_digest(REPO, issue)
    for change in ({"title": "U"}, {"number": 8}, {"id": 709}, {"user": {"id": 2}},
                   {"body": BODY.replace("checks", "check")},
                   {"body": BODY.replace("Budget: $3\n", "")},
                   {"body": BODY + "Budget: $3\n"},
                   {"body": BODY.replace("Budget: $3", "Budget: $3 and more")},
                   # Only the budget line is set aside, never what surrounds it
                   # (independent QA of 25a78ec, finding 2).
                   {"body": BODY.replace("\n\nBudget", "\nBudget")},
                   {"body": BODY.replace("Budget: $3", "Budget:\n\n$3")},
                   {"body": BODY.replace("Budget: $3", "Budget: (set aside)")}):
        assert task_scope(REPO, {**issue, **change}) != scope
    assert task_scope(REPO.upper(), issue) == scope
    assert task_scope("other/repo", issue) != scope


def _journal_records(api, gh, issue, records, *, task=True, secret=SECRET, login=LOGIN,
                     lane=None):
    journal = Journal(gh, issue["number"], task_digest(REPO, issue), login, secret,
                      task=issue if task else None, lane=lane)
    for record in records:
        journal.write(record)


START = {"action": "start", "stage": "ready", "head": None, "attempt": 1,
         "vendor": "anthropic", "peer": "peer-anthropic"}


def test_records_signed_before_this_change_are_kept_across_a_budget_raise(remote):  # noqa: F811
    """Journals already on issues (#128, #130) carry the exact-text digest
    only. They are recognised when the issue differs from that text in the
    budget amount alone."""
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY
    old = dict(api.issues[7])
    _journal_records(api, gh, old, [START], task=False)   # as signed before
    for raised in ("$15", "$8", "$12.5", "$0.75", "$1000"):
        api.issues[7]["body"] = BODY.replace("$3", raised)
        assert _signed(api, gh) and _signed(api, gh)[0]["attempt"] == 1, raised
    # Not when anything else changed, nor for an amount outside the bounded
    # search (the task then pauses for a person, as it did before).
    api.issues[7]["body"] = BODY.replace("checks", "check").replace("$3", "$15")
    assert _signed(api, gh) == []
    # A record signed when the amount had three decimal places is outside it.
    api.issues[7]["body"] = BODY.replace("$3", "$3.125")
    _journal_records(api, gh, dict(api.issues[7]), [START], task=False)
    api.issues[7]["body"] = BODY.replace("$3", "$15")
    assert len(_signed(api, gh)) == 1


@pytest.mark.parametrize("forgery", ["secret", "login", "issue", "lane", "repo"])
def test_scope_matching_never_admits_records_it_would_not_have_signed(remote, forgery):  # noqa: F811
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY
    issue = dict(api.issues[7])
    if forgery == "secret":
        _journal_records(api, gh, issue, [START], secret=b"y" * 32)
    elif forgery == "login":
        api.comments.setdefault(7, [])
        _journal_records(api, gh, issue, [START])
        for comment in api.comments[7]:
            comment["user"] = {"login": "mallory", "type": "User"}
    elif forgery == "issue":
        # A record signed for another issue, copied here.
        other = {**issue, "number": 8}
        Journal(gh, 8, task_digest(REPO, other), LOGIN, SECRET, task=other).write(START)
        api.comments.setdefault(7, []).extend(api.comments.pop(8, []))
    elif forgery == "lane":
        _journal_records(api, gh, issue, [START], lane="a")
    elif forgery == "repo":
        journal = Journal(gh, 7, task_digest(REPO, issue), LOGIN, SECRET, task=issue)
        journal.context["repo"] = "other/repo"
        journal.write(START)
    api.issues[7]["body"] = BODY.replace("$3", "$15")
    assert _signed(api, gh) == []


def test_a_paused_task_whose_budget_was_raised_is_resumable_from_its_journal(remote):  # noqa: F811
    """resume_if_recoverable reads the same journal as the run."""
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY
    issue = dict(api.issues[7])
    _journal_records(api, gh, issue, [
        {**START, "vendor": "anthropic", "attempt": n, "peer": "peer-anthropic"}
        for n in (1, 2, 3)])
    api.issues[7]["body"] = BODY.replace("$3", "$15")
    api.issues[7]["labels"].append({"name": "needs-human"})
    api.events[7] = [{"event": "labeled", "label": {"name": "needs-human"},
                      "actor": {"login": LOGIN, "type": "Bot"}}]
    api.comments[7].append({"user": {"login": LOGIN, "type": "Bot"},
                            "body": "Ledger's Lab paused this task: x."})
    assert resume_if_recoverable(gh, api.issues[7], task_digest(REPO, api.issues[7]),
                                 LOGIN, SECRET)


def test_the_budget_line_is_matched_in_linear_time():
    """Independent QA of 25a78ec, finding 1: ``^\\s*`` under re.M was quadratic
    on a body of blank lines (12.5 s for 65,000)."""
    import time
    issue = {"number": 7, "id": 708, "user": {"id": 1}, "title": "T",
             "body": "\n" * 200_000 + "Budget: x"}
    started = time.perf_counter()
    task_scope(REPO, issue)
    assert time.perf_counter() - started < 1.0


def test_a_record_is_read_only_on_its_own_issue_even_with_the_same_scope(remote):  # noqa: F811
    """Independent QA of 25a78ec, finding 4: prove the issue check itself, with
    a record whose digest and scope would otherwise both match."""
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY
    issue = dict(api.issues[7])
    journal = Journal(gh, 7, task_digest(REPO, issue), LOGIN, SECRET, task=issue)
    journal.context["issue"] = 8          # signed for issue 8, same digest and scope
    journal.write(START)
    assert _signed(api, gh) == []
    api.issues[7]["body"] = BODY.replace("$3", "$15")
    assert _signed(api, gh) == []


def test_a_replay_mixing_records_from_before_and_after_this_change(remote):  # noqa: F811
    """Old records (digest only) and new ones (with scope) make one journal."""
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY
    issue = dict(api.issues[7])
    _journal_records(api, gh, issue, [START], task=False)            # before
    _journal_records(api, gh, issue, [{**START, "action": "failed",  # after
                                       "reason": "the task budget ran out",
                                       "budget": True, "usd": 0.5}])
    api.issues[7]["body"] = BODY.replace("$3", "$15")
    signed = _signed(api, gh)
    assert [r["action"] for r in signed] == ["start", "failed"]
    assert "scope" not in signed[0] and signed[1]["scope"] == task_scope(REPO, api.issues[7])
    handoff = Handover(signed)
    assert handoff.spent_usd == 0.5 and handoff.attempts["ready"] == []


def test_legacy_records_are_not_searched_when_the_body_has_two_budget_lines(remote):  # noqa: F811
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY + "Budget: $4\n"
    _journal_records(api, gh, dict(api.issues[7]), [START], task=False)
    api.issues[7]["body"] = BODY.replace("$3", "$15") + "Budget: $4\n"
    assert _signed(api, gh) == []


@pytest.mark.parametrize("body", ["Do it.\r\nBudget: $3\r\n", "Budget: $3\r\n\r\nmore",
                                  "Do it.\r\nBudget: $3"])
def test_bodies_with_windows_line_endings_keep_their_budget_and_scope(body):
    """Independent QA of baa2b86: GitHub's web form writes \\r\\n. The explicit
    budget must still be read (never the larger size default), and raising it
    must still keep the journal."""
    from runtime.workforce import task_budget
    issue = {"number": 7, "id": 708, "user": {"id": 1}, "title": "T", "body": body}
    assert task_budget(issue) == 3.0
    raised = {**issue, "body": body.replace("$3", "$15")}
    assert task_budget(raised) == 15.0
    assert task_scope(REPO, raised) == task_scope(REPO, issue)
    assert task_scope(REPO, {**issue, "body": "Other.\r\n" + body}) != task_scope(REPO, issue)


def test_legacy_records_on_a_windows_line_ending_body_are_kept(remote):  # noqa: F811
    api, gh = _staging(remote)
    api.issues[7]["body"] = BODY.replace("\n", "\r\n")
    _journal_records(api, gh, dict(api.issues[7]), [START], task=False)
    api.issues[7]["body"] = BODY.replace("\n", "\r\n").replace("$3", "$15")
    assert len(_signed(api, gh)) == 1
