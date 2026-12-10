"""Local simulation only; no provider calls or repository writes."""
import asyncio
from dataclasses import dataclass, field

STAGES = ("ready", "review:1", "review:2", "merge:ready")

@dataclass
class Task:
    key: str
    stage: int = 0
    platforms: set = field(default_factory=set)
    peers: set = field(default_factory=set)
    held: bool = False
    busy: bool = False

class Dispatcher:
    def __init__(self, workers):
        self.workers = workers
        self.tasks = {}
        self.deliveries = set()
        self.stopped = False
        self.lock = asyncio.Lock()
        self.audit = []

    async def submit(self, delivery, key):
        async with self.lock:
            if delivery in self.deliveries:
                return False
            self.deliveries.add(delivery)
            self.tasks.setdefault(key, Task(key))
            return True

    async def step(self, peer, platform, worker):
        async with self.lock:
            if self.stopped:
                return False
            eligible = [t for t in self.tasks.values()
                        if not t.busy and not t.held and t.stage < 3
                        and peer not in t.peers and platform not in t.platforms]
            if not eligible:
                return False
            task = max(eligible, key=lambda t: t.stage)
            task.busy = True
            stage = task.stage
        try:
            passed = await worker(task.key, STAGES[stage])
            async with self.lock:
                if passed is True and not self.stopped and not task.held:
                    task.peers.add(peer)
                    task.platforms.add(platform)
                    task.stage += 1
                    self.audit.append((task.key, peer, platform, STAGES[task.stage]))
                    return True
                task.held = True
                return False
        except BaseException:
            async with self.lock:
                task.held = True
            raise
        finally:
            async with self.lock:
                task.busy = False

    async def dispatch(self):
        while not self.stopped:
            results = await asyncio.gather(
                *(self.step(peer, platform, worker)
                  for peer, platform, worker in self.workers))
            if not any(results):
                break
