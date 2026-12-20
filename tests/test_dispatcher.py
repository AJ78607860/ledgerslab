import asyncio

import pytest

from runtime.dispatcher import Dispatcher, Peer, Result, blocked_tasks
from runtime.sim import fake_worker, simulate, team
from runtime.store import AWAITING_CI, PASS, READY, REVIEW1, Store


def run(coro):
    return asyncio.run(coro)


def test_five_peers_take_tasks_through_three_vendors():
    store = Store()
    for i in range(20):
        store.upsert_task(f"t{i}")
    m = run(Dispatcher(store, team(5)).run())
    assert m.completed == 60
    for t in store.tasks():
        assert t.stage == AWAITING_CI
        vendors = [v for _, v, _ in store.touches(t.key)]
        peers = [p for p, _, _ in store.touches(t.key)]
        assert len(set(vendors)) == 3 and len(set(peers)) == 3


def test_concurrency_limit_respected():
    store, live, peak = Store(), [0], [0]

    async def worker(job):
        live[0] += 1
        peak[0] = max(peak[0], live[0])
        await asyncio.sleep(0.01)
        live[0] -= 1
        return Result(PASS, sha="s")
    for i in range(10):
        store.upsert_task(f"t{i}")
    peers = [Peer(f"p{i}", f"v{i}", worker) for i in range(5)]
    metrics = run(Dispatcher(store, peers, concurrency=2).run())
    assert peak[0] == metrics.peak_workers == 2
    assert metrics.active_workers == 0
    with pytest.raises(ValueError):
        Dispatcher(store, peers, concurrency=0)


def test_single_vendor_team_blocks_rather_than_self_reviews():
    store = Store()
    store.upsert_task("t")
    peers = [Peer(f"p{i}", "openai", fake_worker()) for i in range(5)]
    run(Dispatcher(store, peers).run())
    assert store.task("t").stage == REVIEW1
    assert blocked_tasks(store, peers) == ["t"]


def test_worker_exceptions_retry_with_backoff_then_escalate():
    clock = [0.0]
    store = Store(clock=lambda: clock[0], backoff_base=1, max_attempts=2)
    store.upsert_task("t")

    async def broken(job):
        raise RuntimeError("secret-looking detail must not be stored")
    peers = [Peer("p", "v", broken)]
    m = run(Dispatcher(store, peers).run())
    assert m.errors == 1 and store.task("t").attempts == 1
    clock[0] += 1
    run(Dispatcher(store, peers).run())
    assert store.task("t").needs_human
    assert "secret-looking" not in str(store.audit_log("t"))


def test_timeout_counts_as_error():
    store = Store(lease_ttl=1)
    store.upsert_task("t")

    async def slow(job):
        await asyncio.sleep(5)
    m = run(Dispatcher(store, [Peer("p", "v", slow)], job_timeout=0.05).run())
    assert m.errors == 1 and store.task("t").stage == READY


def test_global_stop_halts_dispatch():
    store = Store()
    store.upsert_task("t")
    store.stop("global", "test")
    m = run(Dispatcher(store, team(5)).run())
    assert m.dispatched == 0


def test_stop_mid_run_prevents_further_stages():
    store = Store()
    store.upsert_task("t")

    async def stopper(job):
        store.stop("global")
        return Result(PASS, sha="s")
    run(Dispatcher(store, [Peer("a", "x", stopper), Peer("b", "y", stopper)]).run())
    assert store.task("t").stage == READY and store.touches("t") == []


def test_invalid_outcome_treated_as_error():
    store = Store()
    store.upsert_task("t")

    async def weird(job):
        return Result("merge-it-now", sha="s")
    m = run(Dispatcher(store, [Peer("a", "x", weird)]).run())
    assert m.errors == 1 and store.task("t").attempts == 1


def test_duplicate_peer_ids_rejected():
    with pytest.raises(ValueError):
        Dispatcher(Store(), [Peer("a", "x", fake_worker()), Peer("a", "y", fake_worker())])


def test_simulation_latency_throughput_duplicates():
    r = run(simulate(tasks=100, peers=5, duplicates=2))
    assert r["deliveries_accepted"] == 100 and r["duplicates_rejected"] == 200
    assert r["merge_ready"] == 100 and r["independent_vendors_per_task"]
    # Measured, not promised: dispatch within seconds in local simulation.
    assert r["dispatch_latency_ms_max"] < 5000
    print(r)


def test_recovery_after_crashed_worker():
    clock = [0.0]
    store = Store(clock=lambda: clock[0], lease_ttl=30)
    store.upsert_task("t")
    crashed = store.claim("ghost", "lost-vendor")  # worker dies holding the lease
    assert crashed
    clock[0] += 31
    run(Dispatcher(store, team(3)).run())
    assert store.task("t").stage == AWAITING_CI
