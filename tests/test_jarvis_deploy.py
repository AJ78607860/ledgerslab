"""Sending an agent to work from Quadrahelm (the live map, approved 18 Dec 2026).

The operator's choice is a label the runtime reads as an order preference;
the independence rules still decide, so no model reviews its own work.
Synthetic data only.
"""
import pytest

from runtime.jarvis import WRITE_LABELS, IssueWriter
from runtime.live_pilot import preferred_vendor
from tests.test_jarvis import REPO, Writer, make_jarvis, respond


def test_preference_labels_are_read_per_stage():
    issue = {"labels": [{"name": "agent:openai"}, {"name": "reviewer:xai"}]}
    assert preferred_vendor(issue, "ready") == "openai"
    assert preferred_vendor(issue, "review:1") == "x-ai" and preferred_vendor(issue, "review:2") == "x-ai"  # OpenRouter vendor prefix
    assert preferred_vendor(issue, "redteam") is None             # the red team is never chosen by hand
    assert preferred_vendor({"labels": [{"name": "agent:someone"}]}, "ready") is None
    assert preferred_vendor({"labels": []}, "ready") is None


def test_send_an_agent_asks_first_and_writes_one_allowed_label(tmp_path):
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, "send GPT to #34", can_write=True)
    assert r["proposal"] and writer.calls == []                  # nothing happens before confirmation
    assert "GPT" in r["reply"] and "no model reviews its own work" in r["reply"]
    j.execute(r["proposal"]["token"])
    # #34 is already built, so the only thing that can be chosen is a reviewer.
    assert writer.calls == [("add", 34, "reviewer:openai")]
    r = respond(j, "deploy Grok to #34 as review", can_write=True)
    j.execute(r["proposal"]["token"])
    assert writer.calls[-1] == ("add", 34, "reviewer:xai")   # the fixture's issue labels are fixed


def test_a_builder_cannot_be_chosen_once_a_task_is_built(tmp_path):
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, "send Gemini to #34 to build", can_write=True)
    assert r["proposal"] is None and "already been built" in r["reply"] and writer.calls == []


def test_send_needs_a_task_and_writes(tmp_path):
    j, _ = make_jarvis(tmp_path, writer=None)
    j.poll()
    assert respond(j, "send Claude to #34", can_write=True)["proposal"] is None
    j2, _ = make_jarvis(tmp_path, writer=Writer())
    j2.poll()
    assert "Which task" in respond(j2, "send Claude", can_write=True)["reply"]


def test_writer_allows_only_known_agent_labels():
    assert {"agent:anthropic", "reviewer:google"} <= WRITE_LABELS
    w = IssueWriter("secret-token", REPO, lambda *a: (200, b"{}"))
    with pytest.raises(Exception):
        w.add_label(3, "agent:someone-else")


def test_send_reads_the_role_anywhere_and_comes_before_task_controls(tmp_path):
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, "Send Grok to review #34", can_write=True)          # role before the number
    j.execute(r["proposal"]["token"])
    assert writer.calls[-1] == ("add", 34, "reviewer:xai")
    # Words like "urgent" or "continue" must not take a send sentence over.
    r = respond(j, "urgent: send Gemini to #34 to review, then continue", can_write=True)
    assert r["proposal"] and "Gemini" in r["reply"] and "`reviewer:google`" in r["reply"]


@pytest.mark.parametrize("text", ["put Claude on hold", "move GPT off this task",
                                  "assign Claude to stop working on #34", "take Gemini away from #34",
                                  "remove Grok from #34"])
def test_taking_an_agent_away_is_never_read_as_sending_it(tmp_path, text):
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    respond(j, "open #34", can_write=True)
    r = respond(j, text, can_write=True)
    assert not r["proposal"] or "agent:" not in r["reply"] and "reviewer:" not in r["reply"], r["reply"]


def test_execute_removes_only_agent_labels_and_adds_before_removing(tmp_path):
    writer = Writer()
    writer.labels |= {"reviewer:openai", "reviewer:meta"}
    j, _ = make_jarvis(tmp_path, writer=writer)
    # A forged pending action cannot widen what is removed.
    token = j.propose({"kind": "add_label", "label": "reviewer:xai", "number": 34, "project": "Ledger’s Lab",
                       "replace": ["agent-task", "ready", "reviewer:meta", "reviewer:openai"]}, "test")["token"]
    out = j.execute(token)
    assert out["ok"] and writer.calls == [("add", 34, "reviewer:xai"), ("remove", 34, "reviewer:openai")]
    assert {"agent-task", "ready", "reviewer:meta"} <= writer.labels


def test_a_new_choice_replaces_the_earlier_label_for_that_role(tmp_path):
    writer = Writer()
    j, reader = make_jarvis(tmp_path, writer=writer)
    reader.issue["labels"] += [{"name": "reviewer:openai"}, {"name": "reviewer:meta"}]
    writer.labels |= {"reviewer:openai", "reviewer:meta"}
    j.poll()
    r = respond(j, "send Grok to #34 to review", can_write=True)
    assert "in place of `reviewer:openai`" in r["reply"] and "meta" not in r["reply"]
    j.execute(r["proposal"]["token"])
    assert writer.calls == [("add", 34, "reviewer:xai"), ("remove", 34, "reviewer:openai")]
    assert "reviewer:meta" in writer.labels


@pytest.mark.parametrize("text", ["send claude to #34 to take over the review",
                                  "send gpt to #34 to kick off the review",
                                  "deploy grok to #34 to review and remove the dead code",
                                  "send gpt to review #34 and stop worrying"])
def test_later_words_do_not_cancel_a_send(tmp_path, text):
    j, _ = make_jarvis(tmp_path, writer=Writer())
    j.poll()
    r = respond(j, text, can_write=True)
    assert r["proposal"] and "reviewer:" in r["reply"], r["reply"]


def test_a_builder_can_be_chosen_for_a_task_not_yet_started(tmp_path):
    writer = Writer()
    j, reader = make_jarvis(tmp_path, writer=writer)
    reader.journal = []                      # no stage has run
    real_get = reader.get
    reader.get = lambda path: [] if "/pulls?" in path else real_get(path)
    j.poll()
    r = respond(j, "send Gemini to #34", can_write=True)
    assert r["proposal"] and "`agent:google`" in r["reply"] and "first build only" in r["reply"], r["reply"]
    j.execute(r["proposal"]["token"])
    assert writer.calls == [("add", 34, "agent:google")]


def test_an_agent_is_never_sent_to_an_issue_that_is_not_agent_work(tmp_path):
    writer = Writer()
    j, reader = make_jarvis(tmp_path, writer=writer)
    reader.issue["labels"] = [x for x in reader.issue["labels"] if x["name"] != "agent-task"]
    j.poll()
    r = respond(j, "send Claude to #34", can_write=True)
    assert r["proposal"] is None and "isn't agent work" in r["reply"] and writer.calls == []


def test_new_vendors_can_be_asked_for_by_label():
    for v in ("moonshotai", "deepseek", "qwen", "mistralai"):
        assert preferred_vendor({"labels": [{"name": f"agent:{v}"}]}, "ready") == v
