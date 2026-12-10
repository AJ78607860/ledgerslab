import json

import pytest

from runtime.events import EventReceiver, normalise, reconcile, verify_signature
from runtime.sim import sign
from runtime.store import READY, REVIEW1, Store

SECRET = b"test-secret"


def issue(n, labels=("ready",), body=""):
    return {"number": n, "labels": [{"name": x} for x in labels], "body": body}


def pr(n, sha, body="", draft=False, labels=()):
    return {"number": n, "head": {"sha": sha}, "body": body, "draft": draft,
            "labels": [{"name": x} for x in labels]}


def test_signature_checks():
    body = b"{}"
    verify_signature(SECRET, body, sign(SECRET, body))
    for bad in (None, "", "sha1=abc", sign(b"other", body)):
        with pytest.raises(PermissionError):
            verify_signature(SECRET, body, bad)
    with pytest.raises(ValueError):
        verify_signature(b"", body, sign(SECRET, body))


def test_receiver_deduplicates_and_wakes():
    store, woken = Store(), []
    rx = EventReceiver(store, SECRET, wake=lambda: woken.append(1))
    body = json.dumps({"action": "labeled", "issue": issue(7)}).encode()
    assert rx.receive("d1", "issues", body, sign(SECRET, body))
    assert not rx.receive("d1", "issues", body, sign(SECRET, body))
    assert store.task("issue#7").stage == READY and woken == [1]


def test_receiver_rejects_forged_payload_without_side_effects():
    store = Store()
    rx = EventReceiver(store, SECRET)
    body = json.dumps({"action": "labeled", "issue": issue(7)}).encode()
    with pytest.raises(PermissionError):
        rx.receive("d1", "issues", body, sign(b"attacker", body))
    assert store.tasks() == [] and store.record_delivery("d1")


def test_issue_without_ready_label_is_ignored():
    assert [e.kind for e in normalise("issues", {"action": "opened",
                                                 "issue": issue(1, labels=())})] == ["release"]


def test_hold_label_and_dependencies():
    evs = normalise("issues", {"action": "labeled",
                               "issue": issue(2, ("ready", "hold"), "Depends on #1")})
    assert evs[0].depends_on == ("issue#1",)
    assert evs[1].kind == "hold"


def test_pr_linked_to_issue_shares_key_and_tracks_head():
    evs = normalise("pull_request", {"action": "synchronize",
                                     "pull_request": pr(9, "abc", "Fixes #3")})
    assert evs[0].key == "issue#3" and evs[0].stage == REVIEW1 and evs[1].sha == "abc"


def test_ci_events_are_commit_specific():
    ev = normalise("check_run", {"action": "completed", "check_run": {
        "head_sha": "abc", "name": "tests", "conclusion": "failure"}})[0]
    assert (ev.kind, ev.sha, ev.conclusion) == ("ci", "abc", "failure")


def test_reconcile_recovers_missed_events_idempotently():
    store = Store()
    created = reconcile(store, [issue(1), issue(2, labels=())], [pr(5, "s5")])
    assert created == 2
    assert reconcile(store, [issue(1)], [pr(5, "s5")]) == 0
    assert store.task("pr#5").head_sha == "s5"
