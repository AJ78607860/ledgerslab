"""Replay the observed #182 failure sequence with local fake GitHub and no model."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from runtime.handover import Handover, task_digest
from runtime.live_pilot import STAGING, PilotRunner, advance_pilot
from runtime.memory import Memory, brief
from runtime.store import Store
from runtime.workspace import Workspace
from tests.test_caliber_agent import LOGIN, REPO, remote  # noqa: F401
from tests.test_live_pilot import AUTHOR, PROJECT, SECRET
from tests.test_recovery import _failed_stage, _journal, _passed_stage, _staging


def test_stalled_checks_survive_replay_and_require_confirmation(remote, tmp_path):  # noqa: F811
    api, gh = _staging(remote)
    head = "6" * 40
    issue = api.issues[7]
    issue["title"] = "Report observed worker concurrency by project"

    class StopBeforeModel(Exception):
        pass

    def offline(*, workforce):
        assert workforce is True
        raise StopBeforeModel

    def observe():
        with pytest.raises(StopBeforeModel):
            advance_pilot(gh, offline, Store(), LOGIN, replace(PROJECT, base_branch=STAGING),
                          7, task_digest(REPO, issue), {AUTHOR}, SECRET, 8, 0, allow_local=True,
                          clone_url=str(remote), autonomous=True, sleep=lambda _: None)

    def failures(stage, costs):
        events = _failed_stage(stage, "google", head,
                               "the model kept sending empty replies; 6 unreadable replies")
        for failure, cost in zip(events[1::2], costs, strict=True):
            failure["usd"] = cost
        return events

    events = _passed_stage("ready", "openai", None)
    events[1]["result"] = head
    events += failures("review:1", [0.1912, 0.18, 0.1427])
    _journal(api, gh, events)
    observe()
    observe()
    memory = Memory(gh, LOGIN, SECRET, trusted={AUTHOR})
    assert len(memory.read()) == 1
    _journal(api, gh, [Handover(events).reassign_intent("anthropic")]
             + _passed_stage("review:1", "anthropic", head)
             + failures("redteam", [0.051941, 0.419233, 0.4409]))
    observe()
    observe()
    lessons = memory.read()
    assert [(l.evidence["stage"], l.evidence["attempts"], l.evidence["usd"]) for l in lessons] == [
        ("review:1", 3, 0.5139), ("redteam", 3, 0.912074)]
    query = "Measure worker concurrency across projects"
    assert not memory.relevant(query)
    comment = api.comments[memory.issue()][1]
    user = {"id": AUTHOR, "type": "User"}
    api.reactions = {comment["id"]: [{"content": "+1", "user": user}]}
    fresh = Memory(gh, LOGIN, SECRET, trusted={AUTHOR})
    assert len(fresh.relevant(query)) == 1
    assert "red team" in brief(fresh.relevant(query))
    assert not fresh.relevant("unrelated invoice payments")

    def next_brief():
        runner = PilotRunner(gh, [], Store(), LOGIN, str(remote), 8, True, PROJECT)
        runner.memory = Memory(gh, LOGIN, SECRET, trusted={AUTHOR})
        task = SimpleNamespace(issue=8, title=query, body="Use synthetic fixtures")
        return runner._brief(task, Workspace(tmp_path), "build"), runner.lessons_used

    prompt, refs = next_brief()
    assert "red team" in prompt and refs == ["#7"]
    assert lessons[0].text not in prompt
    api.reactions[comment["id"]].append({"content": "-1", "user": user})
    assert not fresh.relevant(query)
    prompt, refs = next_brief()
    assert "red team" not in prompt and refs == []
