"""Event-driven dispatcher for a flat team of interchangeable peers.

Peers sleep on an asyncio event and wake when new work arrives, a retry
becomes due or a lease expires; there is no fixed polling interval. The
dispatcher never merges or deploys: tasks stop at ``merge:ready`` for a human.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol

from .control import ControlBlocked
from .store import ERROR, PASS, REJECT, Claim, StaleLease, Store

log = logging.getLogger("ledgerslab.dispatcher")


@dataclass(frozen=True)
class Job:
    key: str
    stage: str
    head_sha: str | None
    fence: int
    peer_id: str | None = None


@dataclass(frozen=True)
class Result:
    outcome: str  # PASS, REJECT or ERROR
    sha: str | None = None
    summary: str = ""
    cost_usd: float = 0.0


class Worker(Protocol):
    def __call__(self, job: Job) -> Awaitable[Result]: ...


@dataclass(frozen=True)
class Peer:
    id: str
    vendor: str  # underlying model vendor, used for independence checks
    worker: Callable[[Job], Awaitable[Result]]


_FROM_ENV = object()
CONTROL_RECHECK_SECONDS = 30.0
# Refusals specific to the refused peer's model, provider or identity.
PEER_SCOPES = ("model:", "agent:", "budget:model:", "budget:provider:", "budget:agent:",
               "limit:request")


@dataclass
class Metrics:
    started: float = field(default_factory=time.monotonic)
    dispatched: int = 0
    completed: int = 0
    errors: int = 0
    stale: int = 0
    control_releases: int = 0
    active_workers: int = 0
    peak_workers: int = 0
    busy_seconds: float = 0.0
    latencies: list = field(default_factory=list)


class Dispatcher:
    def __init__(self, store: Store, peers: list[Peer], concurrency: int | None = None,
                 job_timeout: float | None = None, idle_exit: bool = True,
                 keys: dict[str, int] | None = None, control=_FROM_ENV):
        if len({p.id for p in peers}) != len(peers):
            raise ValueError("peer ids must be unique")
        self.store = store
        self.peers = peers
        if concurrency is not None and (type(concurrency) is not int or concurrency < 1):
            raise ValueError("dispatcher concurrency must be positive")
        self.concurrency = len(peers) if concurrency is None else concurrency
        self.job_timeout = job_timeout or store.lease_ttl * 0.8
        self.idle_exit = idle_exit
        self.keys = keys
        if control is _FROM_ENV:
            from .control import gate_from_env
            control = gate_from_env()
        # Administrator controls: master stop, project and agent pauses.
        self.control = control
        # Tasks released by a request-level control (all-LLM switch, disabled
        # model, budget): not claimed again before this time, so the
        # dispatcher can go quiescent or recheck instead of spinning or hanging.
        # Keyed by (task, peer id); peer None means the hold applies to every
        # peer (task-wide switches and budgets).
        self._held: dict[tuple[str, str | None], float] = {}
        self.control_recheck = CONTROL_RECHECK_SECONDS
        self.metrics = Metrics()
        self._events = {p.id: asyncio.Event() for p in peers}
        self._slots = asyncio.Semaphore(self.concurrency)
        self._submitted: dict[str, float] = {}
        self._active = 0
        self._closing = False

    # Called by the webhook receiver (thread-safe via call_soon_threadsafe).
    def wake(self, key: str | None = None) -> None:
        if key is not None:
            self._submitted.setdefault(key, time.monotonic())
        for ev in self._events.values():
            ev.set()

    def close(self) -> None:
        self._closing = True
        self.wake()

    def _agent_blocked(self, peer: Peer) -> bool:
        return self.control is not None and self.control.execution_block(agent=peer.id) is not None

    def _task_blocked(self, key: str, peer_id: str | None = None) -> bool:
        now = self.store.clock()
        for scope in ((key, None), (key, peer_id)):
            held = self._held.get(scope)
            if held is not None:
                if now < held:
                    return True
                del self._held[scope]
        return self.control is not None and self.control.task_blocked(key)

    def _next_recheck(self) -> float | None:
        # Expired holds are dropped here too: a task may have left the claim
        # stages, so _task_blocked would never see (and clear) them.
        now = self.store.clock()
        for scope in [s for s, until in self._held.items() if until <= now]:
            del self._held[scope]
        return min(self._held.values(), default=None)

    async def _invoke(self, peer: Peer, job: Job) -> Result:
        """Count overlapping worker calls only, including failed calls."""
        self.metrics.active_workers += 1
        self.metrics.peak_workers = max(self.metrics.peak_workers, self.metrics.active_workers)
        try:
            return await peer.worker(job)
        finally:
            self.metrics.active_workers -= 1

    async def _run_one(self, peer: Peer) -> bool:
        if self.store.stopped("peer:" + peer.id, "vendor:" + peer.vendor):
            return False
        if self._agent_blocked(peer):
            return False
        claim = self.store.claim(peer.id, peer.vendor, self.keys,
                                 lambda key: self._task_blocked(key, peer.id))
        if claim is None:
            return False
        self.metrics.dispatched += 1
        t0 = self._submitted.pop(claim.key, None)
        if t0 is not None:
            self.metrics.latencies.append(time.monotonic() - t0)
        job = Job(claim.key, claim.stage, claim.head_sha, claim.fence, claim.peer)
        begin = time.monotonic()
        try:
            result = await asyncio.wait_for(self._invoke(peer, job), self.job_timeout)
        except asyncio.CancelledError:
            raise
        except ControlBlocked as exc:
            # An administrator switch, not a failure: give the lease back
            # without consuming a retry, and acknowledge the cancellation.
            self.store.release(claim, exc.reason)
            # A refusal tied to this peer's model or identity must not stop
            # other authorised peers from taking the task.
            holder = peer.id if exc.scope.startswith(PEER_SCOPES) else None
            self._held[(claim.key, holder)] = self.store.clock() + self.control_recheck
            self.metrics.control_releases += 1
            self._acknowledge(exc.scope, peer.id)
            return False
        except Exception as exc:  # worker failure: retry with backoff
            log.warning("worker %s failed on %s: %s", peer.id, claim.key, type(exc).__name__)
            result = Result(ERROR, summary=type(exc).__name__)
        finally:
            self.metrics.busy_seconds += time.monotonic() - begin
        return self._finish(claim, result)

    def _acknowledge(self, scope: str, actor: str) -> None:
        source = getattr(self.control, "source", None)
        if hasattr(source, "acknowledge"):
            source.acknowledge(lambda s: s == scope or scope in ("master", "llm")
                               or s in ("master", "llm"), actor)

    def _finish(self, claim: Claim, result: Result) -> bool:
        if result.outcome not in (PASS, REJECT, ERROR):
            result = Result(ERROR, summary="invalid outcome")
        try:
            self.store.complete(claim, result.outcome, result.sha, result.summary,
                                result.cost_usd)
        except StaleLease:
            self.metrics.stale += 1
            return True
        except ValueError as exc:
            self.store.complete(claim, ERROR, summary=str(exc))
            self.metrics.errors += 1
            return True
        if result.outcome == ERROR:
            self.metrics.errors += 1
        else:
            self.metrics.completed += 1
        self.wake()  # a completed stage may unlock the next one
        return True

    async def _peer_loop(self, peer: Peer) -> None:
        ev = self._events[peer.id]
        while not self._closing:
            ev.clear()  # cleared before looking, so no wake-up can be lost
            async with self._slots:
                self._active += 1
                try:
                    worked = await self._run_one(peer)
                finally:
                    self._active -= 1
            if worked:
                continue
            candidates = [t for t in (self.store.next_wakeup(), self._next_recheck())
                          if t is not None]
            nxt = min(candidates, default=None)
            timeout = None if nxt is None else max(0.0, nxt - self.store.clock())
            if self.control is not None:
                # Control changes are not delivered as events: recheck at a
                # bounded interval so a cleared pause resumes on its own.
                timeout = self.control_recheck if timeout is None else min(
                    timeout, self.control_recheck)
            try:
                await asyncio.wait_for(ev.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    async def run(self) -> Metrics:
        """Run peers until closed (or, with idle_exit, until nothing is
        eligible and nothing is running)."""
        tasks = [asyncio.create_task(self._peer_loop(p)) for p in self.peers]
        try:
            if self.idle_exit:
                while True:
                    await asyncio.sleep(0)
                    if self._quiescent():
                        break
                    await asyncio.sleep(0.005)
                self.close()
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
        return self.metrics

    def _quiescent(self) -> bool:
        if self._active:
            return False
        if self.store.stopped():
            return True
        # Eligible work for any peer?
        for p in self.peers:
            if self.store.stopped("peer:" + p.id, "vendor:" + p.vendor):
                continue
            if self._has_eligible(p):
                return False
        return True

    def _has_eligible(self, peer: Peer) -> bool:
        # Claiming then immediately releasing would mutate fences; instead
        # check eligibility via a read-only query mirroring Store.claim.
        db = self.store.db
        with self.store._lock:
            now = self.store.clock()
            rows = db.execute(
                "SELECT key, depends_on FROM tasks WHERE stage IN ('ready','review:1','review:2')"
                " AND held=0 AND needs_human=0 AND next_attempt_at<=?"
                " AND (lease_owner IS NULL OR lease_expires<=?)"
                " AND key NOT IN (SELECT key FROM touches WHERE peer=? OR vendor=?)",
                (now, now, peer.id, peer.vendor)).fetchall()
            done = {r[0] for r in db.execute("SELECT key FROM tasks WHERE stage='done'")}
        if self._agent_blocked(peer):
            return False
        return any((self.keys is None or r[0] in self.keys)
                   and set(json.loads(r[1])) <= done
                   and not self._task_blocked(r[0], peer.id) for r in rows)


def blocked_tasks(store: Store, peers: list[Peer]) -> list[str]:
    """Active tasks that no configured peer may take (independence would be
    violated). These need a human rather than a silent policy relaxation."""
    vendors = {p.vendor for p in peers}
    blocked = []
    for t in store.tasks():
        if t.stage not in ("ready", "review:1", "review:2") or t.held or t.needs_human:
            continue
        touched = {v for _, v, _ in store.touches(t.key)}
        if not vendors - touched:
            blocked.append(t.key)
    return blocked
