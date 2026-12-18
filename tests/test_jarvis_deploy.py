"""Sending an agent to work from JARVIS (the live map, approved 18 Dec 2026).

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
    assert preferred_vendor(issue, "review:1") == "xai" and preferred_vendor(issue, "review:2") == "xai"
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
    [(op, number, label)] = writer.calls
    assert op == "add" and number == 34 and label in ("agent:openai", "reviewer:openai")
    r = respond(j, "deploy Grok to #34 as review", can_write=True)
    j.execute(r["proposal"]["token"])
    assert writer.calls[-1] == ("add", 34, "reviewer:xai")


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
