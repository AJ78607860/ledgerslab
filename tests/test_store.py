import threading

import pytest

from runtime.store import (AWAITING_CI, DONE, ERROR, MERGE_READY, PASS, READY, REJECT,
                           REVIEW1, REVIEW2, StaleLease, Store)


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return Store(":memory:", clock=clock, lease_ttl=60, max_attempts=3, backoff_base=10)


def advance(store, key, peer, vendor, sha):
    c = store.claim(peer, vendor)
    assert c and c.key == key
    return store.complete(c, PASS, sha)


def test_full_pipeline_requires_three_vendors_and_ci(store):
    store.upsert_task("issue#1")
    assert advance(store, "issue#1", "a", "openai", "s1") == REVIEW1
    assert advance(store, "issue#1", "b", "anthropic", "s2") == REVIEW2
    assert advance(store, "issue#1", "c", "google", "s2") == AWAITING_CI
    store.record_ci("s2", "check:tests", "success")
    assert store.task("issue#1").stage == MERGE_READY  # human merges, never the runtime


def test_same_peer_or_vendor_cannot_take_later_stage(store):
    store.upsert_task("t")
    advance(store, "t", "a", "openai", "s1")
    assert store.claim("a", "anthropic") is None      # same peer
    assert store.claim("b", "openai") is None         # same vendor via another peer
    assert store.claim("b", "anthropic") is not None


def test_priority_finish_check_then_improvement_then_build(store, clock):
    store.upsert_task("build")
    clock.t += 1
    store.upsert_task("improve", stage=REVIEW1, head_sha="x")
    clock.t += 1
    store.upsert_task("finish", stage=REVIEW2, head_sha="y")
    assert [store.claim(p, p).key for p in ("p1", "p2", "p3")] == ["finish", "improve", "build"]


def test_claim_is_exclusive_across_threads_and_connections(tmp_path):
    path = str(tmp_path / "state.db")
    stores = [Store(path) for _ in range(4)]
    stores[0].upsert_task("only")
    won = []

    def grab(i):
        c = stores[i % 4].claim(f"peer{i}", f"vendor{i}")
        if c:
            won.append(c)
    threads = [threading.Thread(target=grab, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 1


def test_expired_lease_is_recovered_and_old_holder_is_fenced(store, clock):
    store.upsert_task("t")
    first = store.claim("a", "openai")
    assert store.claim("b", "anthropic") is None
    clock.t += 61
    second = store.claim("b", "anthropic")
    assert second.fence > first.fence
    with pytest.raises(StaleLease):
        store.complete(first, PASS, "s1")
    assert store.complete(second, PASS, "s1") == REVIEW1


def test_renew_extends_lease(store, clock):
    store.upsert_task("t")
    c = store.claim("a", "openai")
    clock.t += 50
    c = store.renew(c)
    clock.t += 50
    assert store.claim("b", "x") is None
    assert store.complete(c, PASS, "s") == REVIEW1


def test_stale_evidence_rejected_for_finish_check(store):
    store.upsert_task("t", stage=REVIEW2, head_sha="new")
    c = store.claim("a", "openai")
    with pytest.raises(StaleLease):
        store.complete(c, PASS, "old")
    assert store.task("t").stage == REVIEW2
    assert any(e["action"] == "stale_evidence" for e in store.audit_log("t"))


def test_new_commit_resets_verified_work(store):
    store.upsert_task("t", stage=REVIEW2, head_sha="s1")
    c = store.claim("a", "openai")
    store.set_head("t", "s2")
    with pytest.raises(StaleLease):
        store.complete(c, PASS, "s1")
    assert store.task("t").stage == REVIEW1


def test_leaseholder_push_during_improvement_is_not_stale(store):
    store.upsert_task("t", stage=REVIEW1, head_sha="s1")
    c = store.claim("a", "openai")
    store.set_head("t", "s2")  # webhook for the peer's own push
    assert store.complete(c, PASS, "s2") == REVIEW2


def test_errors_back_off_then_need_human(store, clock):
    store.upsert_task("t")
    for attempt in range(3):
        c = store.claim("a", "openai")
        assert c is not None, attempt
        store.complete(c, ERROR, summary="boom")
        assert store.claim("a", "openai") is None  # backing off
        clock.t += 10 * 2 ** attempt
    assert store.task("t").needs_human
    assert store.claim("a", "openai") is None


def test_reject_returns_to_improvement(store):
    store.upsert_task("t", stage=REVIEW2, head_sha="s")
    c = store.claim("a", "openai")
    assert store.complete(c, REJECT, "s") == REVIEW1


def test_dependencies_block_until_done(store):
    store.upsert_task("child", depends_on=["parent"])
    assert store.claim("a", "x") is None
    store.upsert_task("parent")
    assert store.claim("a", "x").key == "parent"
    store.set_stage("parent", DONE, actor="human")
    assert store.claim("b", "y").key == "child"


def test_hold_and_stops(store):
    store.upsert_task("t")
    store.set_hold("t", True)
    assert store.claim("a", "x") is None
    store.set_hold("t", False)
    store.stop("global")
    assert store.claim("a", "x") is None
    store.resume("global")
    store.stop("peer:a")
    assert store.claim("a", "x") is None
    store.stop("vendor:y")
    assert store.claim("b", "y") is None
    assert store.claim("c", "z") is not None


def test_stop_during_work_discards_result(store):
    store.upsert_task("t")
    c = store.claim("a", "x")
    store.stop("global")
    assert store.complete(c, PASS, "s") == READY
    assert store.touches("t") == []


def test_hold_invalidates_active_lease(store):
    store.upsert_task("t")
    c = store.claim("a", "x")
    store.set_hold("t", True)
    with pytest.raises(StaleLease):
        store.complete(c, PASS, "s")


def test_ci_failure_returns_to_improvement(store):
    store.upsert_task("t", stage=REVIEW2, head_sha="s")
    store.complete(store.claim("a", "x"), PASS, "s")
    store.record_ci("s", "check:lint", "success")
    assert store.task("t").stage == MERGE_READY
    store.record_ci("s", "check:tests", "failure")
    assert store.task("t").stage == REVIEW1


def test_audit_trail_records_every_transition(store):
    store.upsert_task("t")
    advance(store, "t", "a", "openai", "s1")
    actions = [e["action"] for e in store.audit_log("t")]
    assert actions == ["created", "claim", "pass"]


def test_state_survives_restart(tmp_path):
    path = str(tmp_path / "s.db")
    s1 = Store(path)
    s1.upsert_task("t")
    s1.record_delivery("d1")
    s2 = Store(path)
    assert s2.task("t").stage == READY
    assert s2.record_delivery("d1") is False
