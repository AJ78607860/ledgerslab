"""Recovery from failed builders, superseded PRs and unreadable replies."""
from __future__ import annotations

from runtime.agent import _parse, parse_action_detail


def test_regex_and_code_escapes_are_kept_not_rejected():
    # \d, \s and \' are invalid JSON escapes that models write in regexes and code.
    assert parse_action_detail(r'{"action":"search","pattern":"\d+\s","path":"runtime"}')[0] == {
        "action": "search", "pattern": r"\d+\s", "path": "runtime"}
    assert parse_action_detail(r'''{"action":"replace","path":"a.js","old":"it\'s","new":"x"}''')[0][
        "old"] == r"it\'s"
    # A valid escaped backslash is left alone.
    assert parse_action_detail(r'{"action":"x","p":"a\\d"}')[0]["p"] == r"a\d"


def test_prose_and_several_fenced_blocks_do_not_hide_the_action():
    text = ('I will use {placeholder} first.\n```json\n{"action":"list","path":"."}\n```\n'
            '```json\n{"action":"read","path":"a"}\n```')
    assert parse_action_detail(text)[0] == {"action": "list", "path": "."}
    assert parse_action_detail('use {x and then {"action":"run_tests"}')[0] == {
        "action": "run_tests"}


def test_unreadable_replies_are_classified_without_echoing_them():
    assert _parse("")[2] == "empty"
    assert _parse("thinking about it")[2] == "no_json"
    assert _parse('{"action":"write","content":"abc')[2] == "unclosed"
    assert _parse('{"path": "a"}')[2] == "no_action"
    assert _parse('{"action": "write",}')[2] == "unparsable"
    assert "secret" not in parse_action_detail('{"secret": 1,}')[1]


# -- builder failover ------------------------------------------------------------

import sys  # noqa: E402
from dataclasses import replace  # noqa: E402

import pytest  # noqa: E402

from runtime.budget import Budget  # noqa: E402
from runtime.github_app import AppAuthError  # noqa: E402
from runtime.handover import MAX_ATTEMPTS, MAX_FAILOVERS, Handover, task_digest  # noqa: E402
from runtime.live_pilot import (STAGING, PilotRunner, advance_pilot, ensure_staging,  # noqa: E402
                                recovery_path, retired_pr)
from runtime.store import Store  # noqa: E402
from tests.test_autonomous import CI_GREEN, Scripted, StagingAPI  # noqa: E402
from tests.test_caliber_agent import LOGIN, REPO, git, remote, team, writer  # noqa: E402,F401
from tests.test_live_pilot import AUTHOR, PROJECT, SECRET, issue  # noqa: E402


def _failed_build(vendor, head=None, attempts=MAX_ATTEMPTS):
    return [{"action": "start", "stage": "ready", "head": head, "attempt": n,
             "vendor": vendor, "peer": f"peer-{vendor}"} for n in range(1, attempts + 1)]


def test_a_builder_that_cannot_finish_is_replaced_by_an_untried_vendor_a_bounded_number_of_times():
    records = _failed_build("a", attempts=MAX_ATTEMPTS - 1)
    assert not Handover(records).stalled  # attempts left: no failover yet
    with pytest.raises(AppAuthError, match="failover"):
        Handover(records + [{"action": "failover", "stage": "ready", "vendor": "b",
                             "from": "a", "head": None, "round": 0}])
    records = _failed_build("a")
    stuck = Handover(records)
    assert stuck.stalled and stuck.can_failover() and stuck.failed_vendor == "a"
    with pytest.raises(AppAuthError):
        stuck.failover_intent("a")  # never the builder that just failed
    with pytest.raises(AppAuthError, match="human intervention"):
        stuck.next_intent("a", "peer-a")  # no fourth attempt for the same builder
    records.append(stuck.failover_intent("b"))
    moved = Handover(records)
    assert moved.builder == "b" and not moved.stalled and moved.attempts["ready"] == []
    assert moved.next_intent("b", "peer-b")["attempt"] == 1
    records += _failed_build("b")
    again = Handover(records)
    with pytest.raises(AppAuthError):
        again.failover_intent("a")  # a vendor that failed this task never builds it again
    records.append(again.failover_intent("c"))
    records += _failed_build("c")
    final = Handover(records)
    assert len(final.failovers) == MAX_FAILOVERS and not final.can_failover()
    assert final.failed_builders == ["a", "b"] and recovery_path(final) is None
    with pytest.raises(AppAuthError, match="failover"):
        Handover(records + [{"action": "failover", "stage": "ready", "vendor": "d",
                             "from": "c", "head": None, "round": 0}])


def _staging(remote):  # noqa: F811
    api = StagingAPI(remote, checks=CI_GREEN)
    issue(api)["user"]["login"] = "maintainer"
    gh = writer(api)
    gh.merge_base = STAGING
    ensure_staging(gh, "ledger/core")
    return api, gh


def test_live_failover_hands_the_build_to_another_vendor_then_merges(remote, monkeypatch):  # noqa: F811
    api, gh = _staging(remote)
    store = Store()
    providers = team(Budget(store, None, enabled=True, env={}))
    tests, passed = {"action": "run_tests"}, {"action": "verdict", "verdict": "pass",
                                               "summary": "Checked"}
    give_up = {"action": "abandon", "reason": "cannot"}
    scripts = {  # issue 7: anthropic builds first, and gives up every time
        "anthropic": [give_up] * MAX_ATTEMPTS + [tests, passed],
        "google": [{"action": "write", "path": "docs/notes.md", "content": "X = 5\n"},
                   tests, {"action": "finish", "summary": "Done"}],
        "openai": [tests, passed],
    }
    seen = []
    for provider in providers:
        provider.transport = Scripted(provider.vendor, provider.vendor != "anthropic",
                                      scripts[provider.vendor], seen)
    monkeypatch.setattr(PilotRunner, "_test_command",
                        lambda *_: f'{sys.executable} -B -c "open(\'docs/notes.md\').read()"')
    reserved = []

    def advance(budget_ok=True):
        return advance_pilot(gh, lambda *, workforce: providers, store, LOGIN,
                             replace(PROJECT, base_branch=STAGING), 7,
                             task_digest(REPO, api.issues[7]), {AUTHOR}, SECRET, 8, 0,
                             allow_local=True, clone_url=str(remote), autonomous=True,
                             sleep=lambda _: None,
                             reserve=lambda usd: reserved.append(usd) or budget_ok)
    for _ in range(MAX_ATTEMPTS):
        assert advance()["stage_failed"] == "ready"
    # Budget first: nothing spendable, no failover, and the reason is exact.
    with pytest.raises(AppAuthError, match=r"no builder could finish .*weekly ceiling"):
        advance(False)
    out = advance()
    assert out["failovers"] == [{"from": "anthropic", "to": "google"}], out
    assert out["merged_to_staging"] is True and reserved == [1.5, 1.5]
    assert any("handed the build to `google`" in c["body"] and "abandoned" in c["body"]
               for c in api.comments[7])
    # The failed builder may review the replacement's work; it wrote none of it.
    assert git("show", "agent/issue-7:docs/notes.md", cwd=api.bare) == "X = 5"
    assert all(not queue for queue in scripts.values())
    # The replacement is told, from the signed journal, why the first builder failed.
    briefs = [body for vendor, body in seen if vendor == "google" and "EARLIER BUILDERS" in body]
    assert briefs and "anthropic: it abandoned the task" in briefs[0]


def test_a_pr_is_retired_only_by_the_app_at_a_signed_fresh_start():
    base = "e" * 40
    handoff = Handover([])
    handoff.recruit_bases = [base]
    pr = {"state": "closed", "merged_at": None, "user": {"login": LOGIN},
          "head": {"sha": base}}
    assert retired_pr(pr, handoff, LOGIN)
    assert not retired_pr({**pr, "user": {"login": "maintainer"}}, handoff, LOGIN)
    # Once the signed journal has reached a head, a closed PR at any other head
    # is a maintainer's closure (on a fresh journal it is a leftover, below).
    handoff.head = "d" * 40
    assert not retired_pr({**pr, "head": {"sha": "f" * 40}}, handoff, LOGIN)
    assert not retired_pr({**pr, "merged_at": "now"}, handoff, LOGIN)
    assert not retired_pr({**pr, "state": "open"}, handoff, LOGIN)


# -- pauses and self-recovery ----------------------------------------------------------

def test_pauses_say_exactly_why_and_which_kind():
    from runtime.__main__ import _advance_autonomously, pause_class

    class Labels:
        writes = []

        def write(self, method, rel, body):
            self.writes.append((rel, body))
    for error, kind in (
            ("no builder could finish the build stage (task budget too low)", "builders-exhausted"),
            ("pilot requires human intervention after rejection or retry limit", "reviews-exhausted"),
            ("existing PR does not match the signed pilot task", "pr-mismatch"),
            ("the task's budget is spent", "budget")):
        assert pause_class({"error": error}) == kind

        def stuck():
            raise AppAuthError(error)
        gh = Labels()
        gh.writes = []
        _advance_autonomously(gh, stuck, 7)
        assert f"<!-- ll-pause {kind} -->" in gh.writes[1][1]["body"]
    assert "Every review round" not in pause_advice_for("builders-exhausted")


def pause_advice_for(kind):
    from runtime.__main__ import pause_advice
    errors = {"builders-exhausted": "no builder could finish the build stage (x)"}
    return pause_advice({"error": errors[kind]})


def _paused(api, *, by=LOGIN, marked=False):
    api.issues[7]["labels"].append({"name": "needs-human"})
    api.events[7] = [{"event": "labeled", "label": {"name": "needs-human"},
                      "actor": {"login": by, "type": "Bot" if by == LOGIN else "User"}}]
    body = "Ledger's Lab paused this task: x." + ("\n\n<!-- ll-pause builders-exhausted -->"
                                                  if marked else "")
    api.comments.setdefault(7, []).append({"user": {"login": LOGIN, "type": "Bot"}, "body": body})


def _journal(api, gh, records):
    from runtime.handover import Journal
    journal = Journal(gh, 7, task_digest(REPO, api.issues[7]), LOGIN, SECRET)
    for record in records:
        journal.write(record)


def test_the_runtime_resumes_a_task_it_paused_only_with_a_signed_way_forward(remote):  # noqa: F811
    from runtime.live_pilot import resume_if_recoverable
    api, gh = _staging(remote)
    digest = task_digest(REPO, api.issues[7])
    _journal(api, gh, _failed_build("anthropic"))
    _paused(api, by="maintainer")  # a person's label stays
    assert resume_if_recoverable(gh, api.issues[7], digest, LOGIN, SECRET) is None
    api.events[7][0]["actor"] = {"login": LOGIN, "type": "Bot"}
    assert resume_if_recoverable(gh, api.issues[7], digest, LOGIN, SECRET)
    assert ("DELETE", "/issues/7/labels/needs-human") in api.writes
    assert "resuming this task by itself" in api.comments[7][-1]["body"]


def test_a_pause_after_every_bounded_path_was_tried_stays_with_a_person(remote):  # noqa: F811
    from runtime.live_pilot import resume_if_recoverable
    api, gh = _staging(remote)
    digest = task_digest(REPO, api.issues[7])
    _journal(api, gh, _failed_build("anthropic"))
    _paused(api, marked=True)  # paused since recovery existed: it already tried
    assert resume_if_recoverable(gh, api.issues[7], digest, LOGIN, SECRET) is None
    assert ("DELETE", "/issues/7/labels/needs-human") not in api.writes


def test_a_legacy_pause_with_no_path_left_is_checked_once(remote):  # noqa: F811
    from runtime.live_pilot import resume_if_recoverable
    api, gh = _staging(remote)
    digest = task_digest(REPO, api.issues[7])
    records = _failed_build("a")
    records.append(Handover(records).failover_intent("b"))
    records += _failed_build("b")
    records.append(Handover(records).failover_intent("c"))
    records += _failed_build("c")
    _journal(api, gh, records)
    _paused(api)
    assert resume_if_recoverable(gh, api.issues[7], digest, LOGIN, SECRET) is None
    assert "stays with a person" in api.comments[7][-1]["body"]
    count = len(api.comments[7])
    assert resume_if_recoverable(gh, api.issues[7], digest, LOGIN, SECRET) is None
    assert len(api.comments[7]) == count  # marked: never checked again
    assert ("DELETE", "/issues/7/labels/needs-human") not in api.writes


def test_discovery_sends_runtime_paused_tasks_and_retired_prs_to_the_work_job():
    from runtime.autonomous import discover
    from tests.test_autonomous import TRUSTED, Queue, task
    bot = {"login": LOGIN, "type": "Bot"}
    person = {"login": "maintainer", "type": "User"}
    labelled = lambda actor: [{"event": "labeled", "label": {"name": "needs-human"},  # noqa: E731
                               "actor": actor}]
    legacy = [{"user": bot, "body": "Ledger's Lab paused this task: x."}]
    marked = [{"user": bot, "body": "Ledger's Lab paused this task: x.\n\n<!-- ll-pause x -->"}]
    gh = Queue([task(1, "needs-human"), task(2, "needs-human"), task(3, "needs-human"),
                task(4, "needs-human", "hold"), task(5)],
               prs={"5": [{"number": 61, "state": "closed", "merged_at": None, "user": bot,
                           "head": {"sha": "e" * 40}}]},
               comments={1: legacy, 2: legacy, 3: marked, 4: legacy},
               events={1: labelled(bot), 2: labelled(person), 3: labelled(bot),
                       4: labelled(bot), 61: [{"event": "closed", "actor": bot}]})
    out = discover(gh, {TRUSTED})
    # 1: the runtime paused it before recovery existed; 5: its PR was retired by the App.
    assert out["tasks"] == [1, 5] and out["recovering"] == [1]
    assert out["skipped"] == {"2": "held", "3": "held", "4": "held"}
    gh.events[61] = [{"event": "closed", "actor": person}]
    assert discover(gh, {TRUSTED})["skipped"]["5"] == "PR closed by a maintainer"


# -- discovery outages -------------------------------------------------------------

def test_transient_discovery_failures_are_retried_then_requeued_not_stalled(monkeypatch, capsys):
    import json as _json
    from pathlib import Path

    import runtime.autonomous as autonomous
    from runtime.__main__ import discover_with_retry, main

    calls, waits = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise AppAuthError("GitHub GET returned HTTP 502")
        return {"tasks": [7]}
    assert discover_with_retry(flaky, sleep=waits.append) == {"tasks": [7]} and waits == [5, 20]

    def denied():
        calls.append(1)
        raise AppAuthError("GitHub GET returned HTTP 403")
    calls.clear()
    with pytest.raises(AppAuthError):
        discover_with_retry(denied, sleep=waits.append)
    assert len(calls) == 1  # not transient: no retry

    def down(*_args, **_kwargs):
        raise AppAuthError("GitHub GET returned HTTP 503")
    monkeypatch.setattr(autonomous, "discover", down)
    monkeypatch.setattr("runtime.__main__.time.sleep", lambda _: None)
    monkeypatch.setenv("LEDGERSLAB", _json.dumps({"on": True, "trusted_ids": [503]}))
    monkeypatch.setenv("LEDGERSLAB_REPOSITORY", REPO)
    monkeypatch.delenv("LEDGERSLAB_STOP", raising=False)
    assert main(["--state", ":memory:", "run", "--discover"]) == 3
    assert '"transient": true' in capsys.readouterr().out
    # The workflow turns exit 3 into an empty queue plus one bounded requeue.
    text = Path(".github/workflows/ledgerslab.yml").read_text()
    assert 'if [ "$code" = 3 ]' in text and "transient=1" in text
    requeue = text.split("\n  requeue:\n", 1)[1]
    assert "needs.discover.outputs.transient == '1'" in requeue and "!cancelled()" in requeue


# -- no self-review after a failover in a revision round (PR 32 review) ------------

def test_a_failover_after_a_signed_build_starts_afresh_so_no_builder_reviews_its_code():
    built = [{"action": "start", "stage": "ready", "head": None, "attempt": 1,
              "vendor": "a", "peer": "peer-a"}]
    built.append({**built[0], "action": "passed", "result": "1" * 40, "tests_passed": True})
    for stage, vendor, action in (("review:1", "b", "passed"), ("review:2", "c", "rejected")):
        start = {"action": "start", "stage": stage, "head": "1" * 40, "attempt": 1,
                 "vendor": vendor, "peer": f"peer-{vendor}"}
        built += [start, {**start, "action": action, "result": "1" * 40, "tests_passed": True,
                          "findings": "X must be 2"}]
    records = built + _failed_build("a", head="1" * 40)
    stuck = Handover(records)
    assert stuck.round == 1 and stuck.stalled and stuck.needs_fresh_base
    # Building on a's signed commits would let a review mostly its own code: refused.
    with pytest.raises(AppAuthError):
        stuck.failover_intent("c")
    old_style = {"action": "failover", "stage": "ready", "vendor": "c", "from": "a",
                 "head": "1" * 40, "round": 1}
    with pytest.raises(AppAuthError, match="failover"):
        Handover(records + [old_style])
    records.append(stuck.failover_intent("c", "e" * 40))
    fresh = Handover(records)
    assert fresh.head == "e" * 40 and fresh.fresh_start and fresh.builders == set()
    assert "X must be 2" in fresh.findings and fresh.builder == "c"
    start = {"action": "start", "stage": "ready", "head": "e" * 40, "attempt": 1,
             "vendor": "c", "peer": "peer-c"}
    records += [start, {**start, "action": "passed", "result": "2" * 40, "tests_passed": True}]
    after = Handover(records)
    assert after.builders == {"c"}
    with pytest.raises(AppAuthError, match="involved"):
        after.next_intent("c", "peer-c")  # the builder never reviews its own head
    assert after.next_intent("a", "peer-a")["stage"] == "review:1"  # a built none of it
    # Replaying a journal where a head's builder reviews it is refused too.
    with pytest.raises(AppAuthError, match="independence"):
        Handover(records + [{"action": "start", "stage": "review:1", "head": "2" * 40,
                             "attempt": 1, "vendor": "c", "peer": "peer-c"}])


def test_live_failover_in_a_revision_round_starts_afresh_and_stays_independent(
        remote, monkeypatch):  # noqa: F811
    api, gh = _staging(remote)
    store = Store()
    providers = team(Budget(store, None, enabled=True, env={}))
    tests = {"action": "run_tests"}
    passed = {"action": "verdict", "verdict": "pass", "summary": "Checked"}
    reject = {"action": "verdict", "verdict": "reject", "summary": "X must be 7"}

    def build(value):
        return [{"action": "write", "path": "docs/notes.md", "content": f"X = {value}\n"},
                tests, {"action": "finish", "summary": "Done"}]
    give_up = {"action": "abandon", "reason": "cannot"}
    scripts = {  # issue 7: anthropic builds, google improves, openai verifies
        "anthropic": build(1) + [give_up] * MAX_ATTEMPTS + [tests, passed],
        "google": [tests, passed] + build(7),
        "openai": [tests, reject, tests, passed],
    }
    seen, roles = [], []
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
    assert advance()["stage_failed"] == "review:2"  # round 1 rejected
    for _ in range(MAX_ATTEMPTS):
        assert advance()["stage_failed"] == "ready"  # anthropic cannot revise it
    out = advance()
    assert out["failovers"] == [{"from": "anthropic", "to": "google"}]
    assert out["merged_to_staging"] is True, out
    assert all(not queue for queue in scripts.values())
    # google rebuilt from staging: none of anthropic's code is on the branch,
    # so anthropic reviewing it reviewed nothing it wrote.
    history = git("log", "-p", "ledger/core..agent/issue-7", cwd=api.bare)
    assert "X = 7" in history and "X = 1" not in history
    assert any("starts afresh" in c["body"] for c in api.comments[7])
    from runtime.handover import Journal
    records = Journal(gh, 7, task_digest(REPO, api.issues[7]), LOGIN, SECRET).read()
    last_round = records[[r["action"] for r in records].index("failover") + 1:]
    reviewers = {r["vendor"] for r in last_round if r["stage"] != "ready"}
    assert reviewers == {"anthropic", "openai"} and "google" not in reviewers


# -- unreadable replies do not use steps; refusals are recorded ------------------------

class Replies:
    """A fake provider with a fixed queue of (text, truncated) replies, each costing $0.01."""
    name, vendor, model = "fake", "fake", "fake"

    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def chat(self, system, messages, max_tokens, task):
        from runtime.providers import Completion
        self.prompts.append(messages[-1]["content"])
        text, truncated = self.replies.pop(0) if self.replies else ('{"action":"list"}', False)
        return Completion("fake", "fake", "fake", text, 1, 1, 0.01, truncated=truncated)


def test_empty_cut_off_and_malformed_replies_are_retried_without_using_steps(remote):  # noqa: F811
    from runtime.agent import MAX_FREE_RETRIES, Agent
    from runtime.workspace import Workspace
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    try:
        model = Replies([("", False), ('{"action":"write","path":"docs/a.md","content":"x', True),
                         ("I think {oops}", False),
                         ('{"action":"write","path":"docs/a.md","content":"done"}', False),
                         ('{"action":"finish","summary":"Done"}', False)])
        o = Agent(model, ws, "true", max_steps=2).run("build", "task")
        # Three unreadable replies, then a write and a finish: only two steps used.
        assert o.status == "finished" and o.steps == 2 and o.free_retries == 3
        assert o.invalid == {"empty": 1, "truncated": 1, "unparsable": 1}
        assert round(o.cost_usd, 2) == 0.05  # every call is still charged
        assert "cut off" in model.prompts[2] and "did not use a step" in model.prompts[2]
        assert "Your reply was empty" in model.prompts[1]
    finally:
        ws.remove()
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    try:
        # The retries are bounded: a model that never answers properly still stops.
        model = Replies([("I think {oops}", False)] * 100)
        o = Agent(model, ws, "true", max_steps=3).run("build", "task")
        assert o.failure == "step limit reached" and o.steps == 3
        assert len(model.prompts) == 3 + MAX_FREE_RETRIES
        # A model that only sends empty replies is stopped sooner still.
        from runtime.agent import MAX_SILENT_REPLIES, SILENT_FAILURE
        model = Replies([("", False)] * 100)
        o = Agent(model, ws, "true", max_steps=3).run("build", "task")
        assert o.failure == SILENT_FAILURE and len(model.prompts) == MAX_SILENT_REPLIES
    finally:
        ws.remove()


def test_refused_actions_are_recorded_by_fixed_reason(remote):  # noqa: F811
    from runtime.agent import Agent
    from runtime.workspace import Workspace, is_safeguard
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    ws.governance = is_safeguard
    try:
        model = Replies([('{"action":"write","path":"runtime/x.py","content":"x"}', False),
                         ('{"action":"read"}', False), ('{"action":"fly"}', False),
                         ('{"action":"finish","summary":"x"}', False)])
        o = Agent(model, ws, "true", max_steps=4).run("build", "task")
        assert o.refused == {"safeguard": 1, "missing_field": 1, "unknown_action": 1,
                             "no_changes": 1}
    finally:
        ws.remove()


def test_reply_and_refusal_reasons_are_signed_and_shown_by_jarvis(remote):  # noqa: F811
    from runtime.handover import Journal
    from runtime.jarvis import decode_journal
    from runtime.live_pilot import reply_fields
    events = [{"invalid_reasons": {"empty": 2, "truncated": 1, "made_up": 5},
               "refused_reasons": {"safeguard": 1}, "free_retries": 3},
              {"invalid_reasons": {"empty": 1, "unparsable": "x"}}]
    fields = reply_fields(events)
    # Fixed codes only, summed; anything else is dropped.
    assert fields == {"unreadable": {"empty": 3, "truncated": 1},
                      "refused": {"safeguard": 1}, "free_retries": 3}
    api, gh = _staging(remote)
    journal = Journal(gh, 7, task_digest(REPO, api.issues[7]), LOGIN, SECRET)
    journal.write({"action": "failed", "stage": "ready", "head": None, "attempt": 1,
                   "vendor": "google", "peer": "peer-google",
                   "reason": "step limit reached; 4 unreadable replies", "usd": 0.2, **fields})
    [record] = decode_journal(api.comments[7], key=SECRET, issue=7, repo=REPO, bot=LOGIN)
    assert record["action"] == "failed" and record["verified"] is True
    assert record["reason"] == "step limit reached; 4 unreadable replies"
    assert record["unreadable"] == {"empty": 3, "truncated": 1}
    assert record["refused"] == {"safeguard": 1} and record["free_retries"] == 3
    # The page renders them (labels for every code the runtime can emit).
    from pathlib import Path
    from runtime.agent import INVALID_KINDS, REFUSAL_KINDS
    script = Path("runtime/tower_assets/jarvis.js").read_text()
    assert "function replyNote" in script and 'case "stage.failed"' in script
    for code in (*INVALID_KINDS, *REFUSAL_KINDS):
        assert f"{code}:" in script, code


# -- a spending limit pauses the task without using an attempt -------------------------

def test_a_budget_refusal_is_costed_signed_and_paused_and_resumes_at_the_same_stage(
        remote, monkeypatch):  # noqa: F811
    from runtime.__main__ import pause_advice, pause_class
    from runtime.budget import BudgetRefused
    from runtime.jarvis import decode_journal
    from runtime.live_pilot import failure_summary
    api, gh = _staging(remote)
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
        # One call is made and charged, then the task's budget refuses the next.
        res = budget.reserve(provider.name, provider.model, "x" * 4000, 100, task=job.key)
        budget.settle(res, 1000, 100)
        raise BudgetRefused("per-task budget exhausted")

    def advance():
        return advance_pilot(gh, lambda *, workforce: providers, store, LOGIN,
                             replace(PROJECT, base_branch=STAGING), 7,
                             task_digest(REPO, api.issues[7]), {AUTHOR}, SECRET, 8, 0,
                             allow_local=True, clone_url=str(remote), autonomous=True,
                             sleep=lambda _: None, reserve=lambda usd: True)
    monkeypatch.setattr(PilotRunner, "_run_stage", out_of_money)
    with pytest.raises(AppAuthError) as stopped:
        for _ in range(4):
            assert not advance().get("stage_failed")  # the build passes first
    # No retry: the pause says it was the budget, and how to resume.
    error = str(stopped.value)
    assert error == "the task budget ran out at the improve stage"
    assert pause_class({"error": error}) == "budget"
    assert "Budget: $N" in pause_advice({"error": error})
    records = decode_journal(api.comments[7], key=SECRET, issue=7, repo=REPO, bot=LOGIN)
    failed = records[-1]
    assert failed["action"] == "failed" and failed["stage"] == "review:1"
    assert failed["reason"] == "the task budget ran out"
    # Its cost is signed although the stage ended before reporting it.
    from runtime.handover import Journal
    signed = Journal(gh, 7, task_digest(REPO, api.issues[7]), LOGIN, SECRET).read()
    assert signed[-1]["usd"] > 0 and signed[-1]["budget"] is True
    # Replay: the stopped attempt is returned, its cost kept, the build kept.
    handoff = Handover(signed)
    assert handoff.stage == "review:1" and handoff.attempts["review:1"] == []
    assert handoff.spent_usd >= signed[-1]["usd"] and handoff.head
    # Once the budget allows it, the same stage resumes and the task merges.
    monkeypatch.setattr(PilotRunner, "_run_stage", real)
    out = advance()
    while not out.get("merged_to_staging") and not out.get("stage_failed"):
        out = advance()
    assert out.get("merged_to_staging") is True, out
    # Any stage, not only the build, gets a reason from fixed codes.
    assert failure_summary([{"stage": "review:2", "failure": "BudgetRefused",
                             "budget": "the weekly budget ran out"}],
                           "anthropic", "review:2") == "the weekly budget ran out"


def test_a_stale_closed_app_pr_does_not_block_a_fresh_task_but_a_closed_current_one_does():
    from runtime.handover import Handover
    from runtime.live_pilot import retired_pr
    app = "ledger-s-lab-pilot[bot]"
    stale = {"state": "closed", "merged_at": None, "user": {"login": app}, "head": {"sha": "a" * 40}}
    # A fresh signed journal (the task was edited, so its digest changed): the
    # App's old closed PR is left over and does not stop the task.
    assert retired_pr(stale, Handover([]), app) is True
    # A PR a person opened, or one that was merged, is never treated as retired.
    assert retired_pr({**stale, "user": {"login": "someone"}}, Handover([]), app) is False
    assert retired_pr({**stale, "merged_at": "2026-12-12T00:00:00Z"}, Handover([]), app) is False


def test_a_safeguard_refusal_says_where_the_agent_may_write(tmp_path):
    import pytest
    from runtime.workspace import Workspace, WorkspaceError, is_safeguard
    ws = Workspace.__new__(Workspace)
    ws.root = tmp_path.resolve()
    ws.governance = is_safeguard
    ws.pilot_docs_only = False
    with pytest.raises(WorkspaceError, match=r"tests/test_overview\*\.py"):
        ws._path("tests/test_cohorts.py", write=True)


# -- a hand-picked agent (Quadrahelm live map) never overrides failover ----------------------

def test_an_agent_label_picks_the_first_builder_but_never_undoes_a_failover(remote, monkeypatch):  # noqa: F811
    api, gh = _staging(remote)
    # The operator asked for anthropic, which then cannot finish: the label must
    # not hand the build back to it, or the task would stall on a failed builder.
    api.issues[7]["labels"].append({"name": "agent:anthropic"})
    store = Store()
    providers = team(Budget(store, None, enabled=True, env={}))
    tests, passed = {"action": "run_tests"}, {"action": "verdict", "verdict": "pass",
                                               "summary": "Checked"}
    give_up = {"action": "abandon", "reason": "cannot"}
    scripts = {
        "anthropic": [give_up] * MAX_ATTEMPTS + [tests, passed],
        "google": [{"action": "write", "path": "docs/notes.md", "content": "X = 5\n"},
                   tests, {"action": "finish", "summary": "Done"}],
        "openai": [tests, passed],
    }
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
    first = advance()
    assert first["stage_failed"] == "ready" and first.get("preferred_vendor") == "anthropic"
    for _ in range(MAX_ATTEMPTS - 1):
        out = advance()
        assert out["stage_failed"] == "ready" and "preferred_vendor" not in out
    out = advance()
    assert out["failovers"] == [{"from": "anthropic", "to": "google"}], out
    assert out["merged_to_staging"] is True and all(not q for q in scripts.values())


# -- a review stage that cannot finish is handed on once (red team #129, 19 Dec) --

def _passed_stage(stage, vendor, head):
    start = {"action": "start", "stage": stage, "head": head, "attempt": 1,
             "vendor": vendor, "peer": f"peer-{vendor}"}
    return [start, {**start, "action": "passed", "result": head, "tests_passed": True}]


def _failed_stage(stage, vendor, head, reason="the model kept sending empty replies"):
    out = []
    for n in range(1, MAX_ATTEMPTS + 1):
        start = {"action": "start", "stage": stage, "head": head, "attempt": n,
                 "vendor": vendor, "peer": f"peer-{vendor}"}
        out += [start, {**start, "action": "failed", "reason": reason}]
    return out


@pytest.mark.rule("QH-2")
def test_a_stalled_first_review_goes_once_to_a_vendor_still_independent():
    head = "1" * 40
    records = _passed_stage("ready", "a", None)
    records[1]["result"] = head
    records += _failed_stage("review:1", "b", head)
    stuck = Handover(records)
    assert stuck.stage_stalled and stuck.can_reassign() and stuck.stage_failed_vendor == "b"
    assert "empty replies" in stuck.stage_failure_reasons("b")
    for vendor in ("a", "b"):          # never the builder, never the vendor that failed
        with pytest.raises(AppAuthError):
            stuck.reassign_intent(vendor)
    records.append(stuck.reassign_intent("c"))
    moved = Handover(records)
    assert not moved.stage_stalled and moved.attempts["review:1"] == []
    with pytest.raises(AppAuthError):
        moved.next_intent("b", "peer-b")   # b can't take this stage back
    assert moved.next_intent("c", "peer-c")["attempt"] == 1
    # c reviews; b, which wrote nothing, may still red-team and verify.
    records += _passed_stage("review:1", "c", head)
    after = Handover(records)
    assert after.stage == "redteam" and "b" not in after.excluded("redteam")
    assert "c" in after.excluded("redteam") and "b" not in after.excluded("review:2")
    # A forged reassignment in the journal is refused.
    with pytest.raises(AppAuthError, match="reassignment"):
        Handover(_passed_stage("ready", "a", None)[:1] + [
            {"action": "reassign", "stage": "review:1", "vendor": "c", "from": "b",
             "head": head, "round": 0}])


def test_a_stalled_red_team_with_no_independent_vendor_left_is_not_handed_on(monkeypatch):
    head = "1" * 40
    records = _passed_stage("ready", "a", None)
    records[1]["result"] = head
    records += _passed_stage("review:1", "b", head)
    records += _failed_stage("redteam", "c", head)
    stuck = Handover(records)
    assert stuck.stage_stalled and stuck.can_reassign()
    # Both other vendors wrote the change, so neither may attack it.
    for vendor in ("a", "b", "c"):
        with pytest.raises(AppAuthError):
            stuck.reassign_intent(vendor)
    # Only fresh independent vendors can take the second handoff.
    records.append(stuck.reassign_intent("d"))
    records += _failed_stage("redteam", "d", head)
    retry = Handover(records)
    # Live policy refuses even a fresh vendor after one handoff.
    assert not retry.can_reassign()
    with pytest.raises(AppAuthError):
        retry.reassign_intent("e")
    monkeypatch.setattr("runtime.handover.MAX_REASSIGNS", 2)
    for vendor in "abcd":
        with pytest.raises(AppAuthError):
            retry.reassign_intent(vendor)
    records.append(retry.reassign_intent("e"))
    records += _failed_stage("redteam", "e", head)
    final = Handover(records)
    assert final.stage_stalled and not final.can_reassign()
    with pytest.raises(AppAuthError):
        final.reassign_intent("f")


def test_a_stalled_stage_pauses_with_its_real_reason():
    from runtime.__main__ import pause_advice, pause_class
    base = "no vendor could finish the red team stage: `google` the model kept sending empty replies"
    report = {"error": base + " (no other independent vendor is available)"}
    assert pause_class(report) == "stage-stalled"
    advice = pause_advice(report)
    assert "Nothing was rejected" in advice and "every review round" not in advice.lower()
    assert "no other vendor is still independent" in advice
    assert "reassignment limit" in pause_advice({"error": base + " (the stage reached its reassignment limit)"})
    once = pause_advice({"error": base + " (it was already handed on once)"})
    assert "already handed on once in this round" in once
    money = pause_advice({"error": base + " (the task's budget is spent)"})
    assert "Budget: $N" in money and "handed on" in money and "alone will not" not in money
    # Without the autonomous runtime, the same stall says the same true thing.
    head = "1" * 40
    records = _passed_stage("ready", "a", None)
    records[1]["result"] = head
    records += _passed_stage("review:1", "b", head) + _failed_stage("redteam", "c", head)
    with pytest.raises(AppAuthError, match="no vendor could finish the red team stage: `c` the "
                                           "model kept sending empty replies"):
        Handover(records).next_intent("c", "peer-c")


def test_only_the_vendor_a_stage_was_handed_to_may_start_it_and_rounds_reset():
    head = "1" * 40
    records = _passed_stage("ready", "a", None)
    records[1]["result"] = head
    records += _failed_stage("review:1", "b", head)
    records.append(Handover(records).reassign_intent("c"))
    moved = Handover(records)
    with pytest.raises(AppAuthError):
        moved.next_intent("d", "peer-d")          # a fourth vendor: not the one named
    with pytest.raises(AppAuthError, match="independence"):
        Handover(records + [{"action": "start", "stage": "review:1", "head": head,
                             "attempt": 1, "vendor": "d", "peer": "peer-d"}])
    # c reviews and rejects: a new round, where the stage may be handed on again.
    start = {"action": "start", "stage": "review:1", "head": head, "attempt": 1,
             "vendor": "c", "peer": "peer-c"}
    records += [start, {**start, "action": "rejected", "findings": "X must be 2"}]
    later = Handover(records)
    assert later.round == 1 and later.reassigned_to == {} and later.reassigned["review:1"] == []


def test_live_stalled_review_is_handed_on_then_merges(remote, monkeypatch):  # noqa: F811
    api, gh = _staging(remote)
    store = Store()
    providers = team(Budget(store, None, enabled=True, env={}))
    tests, passed = {"action": "run_tests"}, {"action": "verdict", "verdict": "pass",
                                               "summary": "Checked"}
    build = [{"action": "write", "path": "docs/notes.md", "content": "X = 5\n"},
             tests, {"action": "finish", "summary": "Done"}]

    class Broken(list):
        """While broken, every reply is unreadable, like a model sending nothing."""
        broken = True

        def pop(self, i=-1):
            return {"nothing": "here"} if self.broken else super().pop(i)

    # anthropic builds; google, the first reviewer, can't produce a readable reply.
    scripts = {"anthropic": build, "google": Broken([tests, passed] * 2),
               "openai": [tests, passed]}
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
    for _ in range(MAX_ATTEMPTS):
        got = advance()
        assert got.get("stage_failed") == "review:1", {k: v for k, v in got.items() if k != "agent_events"}
    scripts["google"].broken = False          # google works again, for the later stages
    out = advance()
    assert out["reassigned"] == [{"stage": "review:1", "from": "google", "to": "openai"}], out
    assert out["merged_to_staging"] is True, out
    assert any("could not finish the review stage" in c["body"] for c in api.comments[7])
    assert not scripts["openai"]                 # openai reviewed in google's place


@pytest.mark.parametrize("two_outages,step_limit", [(False, False), (True, False), (False, True)])
def test_reserve_vendors_complete_review_during_outage(remote, monkeypatch, two_outages, step_limit):  # noqa: F811
    api, gh = _staging(remote)
    store = Store()
    providers = team(Budget(store, None, enabled=True, env={}))
    from runtime.providers import OpenRouterProvider
    providers[0].budget.prices[("openrouter", "qwen/test")] = (1.0, 2.0)
    providers.append(OpenRouterProvider("qwen/test", providers[0].budget, api_key="k" * 20))
    if two_outages:
        monkeypatch.setattr("runtime.handover.MAX_REASSIGNS", 2)
        providers[0].budget.prices[("openrouter", "deepseek/test")] = (1.0, 2.0)
        reserve = OpenRouterProvider("deepseek/test", providers[0].budget, api_key="k" * 20)
        # Issue 7 rotates a five-vendor team by two.
        providers[:] = [providers[3], reserve, providers[1], providers[2], providers[0]]
    else:
        providers[:] = [providers[2], providers[0], providers[3], providers[1]]
    tests, passed = {"action": "run_tests"}, {"action": "verdict", "verdict": "pass",
                                               "summary": "Checked"}
    build = [{"action": "write", "path": "docs/notes.md", "content": "X = 5\n"},
             tests, {"action": "finish", "summary": "Done"}]

    class Broken(list):
        """While broken, every reply is unreadable, like a model sending nothing."""
        broken = True

        def pop(self, i=-1):
            return {"nothing": "here"} if self.broken else super().pop(i)

    # anthropic builds; google, the first reviewer, can't produce a readable reply.
    scripts = {"anthropic": build, "google": Broken([tests, passed]),
               "openai": [tests, passed], "qwen": [tests, passed]}
    if step_limit:
        # Valid actions exhaust all eight steps without a verdict. Google remains
        # eligible for red team, so only the ordering can put Qwen ahead of it.
        scripts["google"] = [{"action": "read", "path": "docs/notes.md"}] * (8 * MAX_ATTEMPTS)
    if two_outages:
        scripts.update(openai=Broken(), qwen=[tests, passed], deepseek=[tests, passed])
    seen = []
    for provider in providers:
        provider.transport = Scripted(provider.vendor, provider.vendor != "anthropic",
                                      scripts[provider.vendor], seen)
    monkeypatch.setattr(PilotRunner, "_test_command",
                        lambda *_: f'{sys.executable} -B -c "open(\'docs/notes.md\').read()"')

    def load(*, workforce):
        assert workforce is True
        return providers

    def advance():
        return advance_pilot(gh, load, store, LOGIN,
                             replace(PROJECT, base_branch=STAGING), 7,
                             task_digest(REPO, api.issues[7]), {AUTHOR}, SECRET, 8, 0,
                             allow_local=True, clone_url=str(remote), autonomous=True,
                             sleep=lambda _: None, reserve=lambda usd: True)
    moves = []
    for _ in range(MAX_ATTEMPTS * (2 if two_outages else 1)):
        got = advance()
        moves.extend(got.get("reassigned", []))
        assert got.get("stage_failed") == "review:1"
    out = advance()
    moves.extend(out["reassigned"])
    expected = [{"stage": "review:1", "from": "google", "to": "openai"}]
    if two_outages:
        expected.append({"stage": "review:1", "from": "openai", "to": "qwen"})
        assert not scripts["deepseek"]
    assert moves == expected
    assert out["merged_to_staging"] is True, out
    assert not scripts["qwen"]
    assert not scripts["openai"]
    if step_limit:
        from runtime.handover import Journal
        from runtime.live_pilot import handoff_vendor

        records = Journal(gh, 7, task_digest(REPO, api.issues[7]), LOGIN, SECRET).read()
        move, = [r for r in records if r["action"] == "reassign"]
        assert (move["from"], move["vendor"]) == ("google", "openai")
        assert "to" not in move  # only the dispatch summary calls the recipient "to"
        handoff = Handover(records[:records.index(move) + 1])
        assert handoff.reassigned["review:1"] == ["google"]
        assert handoff.reassigned_to["review:1"] == "openai"
        assert handoff.stage_failure_reasons("google", "review:1") == "step limit reached"
        assert not handoff.unresponsive()
        assert handoff_vendor(["google", "openai"], set(), handoff.reassigned_from) == "openai"
        attack = next(r for r in records if r["stage"] == "redteam" and r["action"] == "start")
        before = Handover(records[:records.index(attack)])
        assert "google" not in before.excluded("redteam") | before.unresponsive()
        assert attack["vendor"] == "qwen"
    else:
        assert scripts["google"].broken


def test_a_stalled_stage_goes_to_a_fresh_reserve_before_an_exhausted_vendor():
    """Grok review of #215 (c44c212): b used every attempt at review:1, then the
    red team stalled on d with a and c excluded. The handoff picked b; the
    fresh reserve e must go first, exhausted vendors last."""
    from runtime.live_pilot import handoff_vendor
    vendors = ["a", "b", "c", "d", "e"]
    assert handoff_vendor(vendors, {"a", "c", "d"}, {"b"}) == "e"
    # With no fresh vendor left, an exhausted one is still better than none.
    assert handoff_vendor(vendors, {"a", "c", "d", "e"}, {"b"}) == "b"
    assert handoff_vendor(vendors, set(vendors), set()) is None
    # Nothing exhausted: configured order as before.
    assert handoff_vendor(vendors, {"a"}, set()) == "b"


def test_mission_uses_three_pilot_models_with_six_workforce_models(remote, monkeypatch):  # noqa: F811
    import json

    from runtime.budget import BudgetPolicy
    from runtime.pilot_spend import pilot_providers
    from tests.test_autonomous import Model
    from tests.test_live_pilot import SAFE_KEY, pilot_env

    api, gh = _staging(remote)
    store = Store()
    budget = Budget(store, BudgetPolicy(weekly_usd=250), enabled=True, env={})
    pilot = "openai/test-model,anthropic/test-model,google/test-model"
    workforce_models = pilot + ",qwen/m,deepseek/m,mistralai/m"
    env = {**pilot_env(), "LEDGERSLAB_PILOT_MODELS": pilot,
           "LEDGERSLAB_WORKFORCE_MODELS": workforce_models}
    roles = []
    models = {v: Model(v, True, roles) for v in ("openai", "anthropic", "google")}

    def transport(method, url, headers, body, timeout):
        if url.endswith("/key"):
            return 200, json.dumps({"data": SAFE_KEY}).encode()
        if url.endswith("/models"):
            prices = {"prompt": "0.000001", "completion": "0.000002"}
            return 200, json.dumps({"data": [{"id": m, "pricing": prices}
                                             for m in workforce_models.split(",")]}).encode()
        vendor = json.loads(body)["model"].split("/")[0]
        return models[vendor](method, url, headers, body, timeout)

    assert len(pilot_providers(env, budget, transport, workforce=True)) == 6

    def load(*, workforce):
        assert workforce is False
        return pilot_providers(env, budget, transport, workforce=workforce)

    monkeypatch.setattr(PilotRunner, "_test_command",
                        lambda *_: f'{sys.executable} -B -c "open(\'docs/notes.md\').read()"')
    out = advance_pilot(gh, load, store, LOGIN, replace(PROJECT, base_branch=STAGING), 7,
                        task_digest(REPO, api.issues[7]), {AUTHOR}, SECRET, 8, 0,
                        allow_local=True, clone_url=str(remote), autonomous=True,
                        mission_cap_usd=5, mission_live=lambda: True, sleep=lambda _: None)
    assert out["dispatched"] == 4, out
    assert roles == [("anthropic", "build"), ("google", "review"),
                     ("openai", "redteam"), ("openai", "review")]


@pytest.mark.parametrize("status,body,retried", [
    (502, b'{"message":"Bad Gateway"}', True), (503, b"", True), (429, b'{"message": "slow\n down"}', True),
    (403, b'{"message":"Resource not accessible by integration"}', False),
    (422, b'{"message":"GitHub POST returned HTTP 502"}', False)])
def test_a_failed_write_that_quotes_githubs_answer_is_still_judged_by_its_status(status, body, retried):
    """#285: the quoted body must not turn an outage into a pause for a person."""
    from runtime.__main__ import _advance_autonomously, transient
    from runtime.github_app import WriteClient

    down = WriteClient("ghs_X", {}, lambda *_: (status, body), REPO)
    with pytest.raises(AppAuthError) as caught:
        down.write("POST", "/issues/7/comments", {"body": "x"})
    assert transient(caught.value) is retried

    class Recorder:
        def __init__(self):
            self.writes = []

        def write(self, *args):
            self.writes.append(args)

    def advance():
        raise caught.value
    gh = Recorder()
    report = _advance_autonomously(gh, advance, 7)
    assert bool(report.get("needs_human")) is not retried and bool(gh.writes) is not retried
