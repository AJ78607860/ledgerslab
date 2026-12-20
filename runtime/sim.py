"""Local simulation with fake workers and a synthetic repository.

No network, no credentials, no paid calls.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import random
import statistics
import time

from .dispatcher import Dispatcher, Job, Peer, Result
from .events import EventReceiver
from .store import AWAITING_CI, MERGE_READY, PASS, READY, Store

VENDORS = ("openai", "anthropic", "google")


def fake_sha(*parts) -> str:
    return hashlib.sha1("/".join(map(str, parts)).encode()).hexdigest()


def fake_worker(delay: float = 0.001, fail_rate: float = 0.0, seed: int = 0):
    rng = random.Random(seed)

    async def run(job: Job) -> Result:
        await asyncio.sleep(delay)
        if rng.random() < fail_rate:
            raise RuntimeError("synthetic worker failure")
        sha = fake_sha(job.key, job.stage) if job.stage == READY else job.head_sha
        return Result(PASS, sha=sha, summary="synthetic")
    return run


def team(n: int = 5, **kw) -> list[Peer]:
    return [Peer(f"peer-{i + 1}", VENDORS[i % len(VENDORS)], fake_worker(seed=i, **kw))
            for i in range(n)]


def sign(secret: bytes, body: bytes) -> str:
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


async def simulate(tasks: int = 200, peers: int = 5, duplicates: int = 2,
                   delay: float = 0.001) -> dict:
    secret = b"synthetic-webhook-secret"
    store = Store(":memory:")
    disp = Dispatcher(store, team(peers, delay=delay), idle_exit=False)
    receiver = EventReceiver(store, secret, wake=disp.wake)
    accepted = rejected = 0
    t0 = time.monotonic()
    runner = asyncio.create_task(disp.run())
    for i in range(tasks):
        body = json.dumps({"action": "labeled", "issue": {
            "number": i + 1, "labels": [{"name": "ready"}], "body": ""}}).encode()
        for _ in range(1 + duplicates):
            disp.wake(f"issue#{i + 1}")
            if receiver.receive(f"delivery-{i}", "issues", body, sign(secret, body)):
                accepted += 1
            else:
                rejected += 1
        await asyncio.sleep(0)  # events arrive while peers are working
    while any(t.stage != AWAITING_CI for t in store.tasks()):
        await asyncio.sleep(0.005)
    disp.close()
    metrics = await runner
    # CI goes green for every final commit; tasks reach merge:ready (human gate).
    for t in store.tasks():
        store.record_ci(t.head_sha, "check:tests", "success")
    elapsed = time.monotonic() - t0
    lat = metrics.latencies
    done = sum(1 for t in store.tasks() if t.stage == MERGE_READY)
    independent = all(len({v for _, v, _ in store.touches(t.key)}) == 3 for t in store.tasks())
    return {"tasks": tasks, "peers": peers, "peak_workers": metrics.peak_workers,
            "deliveries_accepted": accepted,
            "duplicates_rejected": rejected, "stages_completed": metrics.completed,
            "merge_ready": done, "independent_vendors_per_task": independent,
            "dispatch_latency_ms_median": round(statistics.median(lat) * 1000, 2) if lat else None,
            "dispatch_latency_ms_max": round(max(lat) * 1000, 2) if lat else None,
            "stages_per_second": round(metrics.completed / elapsed, 1),
            "peer_utilisation": round(metrics.busy_seconds / (elapsed * peers), 3),
            "elapsed_seconds": round(elapsed, 3)}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(simulate()), indent=2))
