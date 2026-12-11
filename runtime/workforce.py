"""Elastic workforce: how many agent teams run, and who is recruited when a
team is stuck.

A *team* is the three-vendor cycle for one task (a builder, an independent
improver and an independent verifier). The workforce grows and shrinks with
the queue: one task runs 3 agents, ten tasks 30, up to ``MAX_TEAMS`` teams
(48 agents). Nothing runs permanently; with an empty queue nothing runs.

Budget comes first. A team starts only when its worst-case cost
(``TASK_RESERVE_USD``) fits in what is left of the weekly budget after every
other running team's reservation, and a recruit is taken on only when
``RECRUIT_RESERVE_USD`` is still spendable. The OpenRouter key's own limit
stays the hard outer cap, checked before every model call.

Recruitment: when a team has used every round (each a rejection with
findings), the runtime may recruit one fresh builder for ``RECRUIT_ROUNDS``
more rounds instead of stopping. The recruit is one of the reviewers who
found the defects, picked by track record where there is one, and it gets the
whole review history. Its work still needs two fresh independent passes and
exact-head CI; nothing about review or merge rules changes. After that, a
human decides.
"""
from __future__ import annotations

import hashlib
import math
import random

from .handover import MAX_ROUNDS, MAX_RECRUITS, RECRUIT_ROUNDS, Handover
from .store import AWAITING_CI, READY

AGENTS_PER_TEAM = 3
MAX_TEAMS = 16            # 48 agents; GitHub's concurrent-job limit is the outer bound
TASK_RESERVE_USD = 10.0   # a team's worst case: three rounds of three stages
RECRUIT_RESERVE_USD = 5.0  # two more rounds by a recruited builder and fresh reviewers


def plan(queue: int, weekly_usd: float | None, ceiling: int = MAX_TEAMS,
         spent_usd: float = 0.0, reserve_usd: float = TASK_RESERVE_USD) -> dict:
    """Teams to run now: no more than the queue, the ceiling, or the budget
    can cover at a full reservation each."""
    ceiling = max(1, min(int(ceiling), MAX_TEAMS))
    affordable = (ceiling if weekly_usd is None
                  else max(0, math.floor((weekly_usd - spent_usd) / reserve_usd)))
    teams = max(0, min(queue, ceiling, affordable))
    return {"teams": teams, "agents": teams * AGENTS_PER_TEAM,
            "reserved_usd": round(teams * reserve_usd, 2), "queued": queue,
            "budget_limited": affordable < min(queue, ceiling)}


def choose_recruit(history: list[dict], builder: str | None, scores: dict | None = None) -> str | None:
    """A reviewer who found this task's defects, never the stuck builder.
    With a track record (vendor -> builds merged / builds attempted), the best
    builder among them is chosen; otherwise the most recent critic."""
    critics = []
    for item in reversed(history):
        vendor = item.get("vendor")
        if vendor and vendor != builder and vendor not in critics:
            critics.append(vendor)
    if not critics:
        return None
    if scores:
        return max(critics, key=lambda v: (scores.get(v, 0.0), -critics.index(v)))
    return critics[0]


# -- simulation ---------------------------------------------------------------
# Synthetic tasks and fake models, driven through the real Handover state
# machine (rounds, independence, recruitment bounds). No network, no keys.

VENDORS = ("openai", "anthropic", "google")
DOMAINS = ("api", "ui", "docs", "data")
STAGE_MINUTES = 10


def _sha(*parts) -> str:
    return hashlib.sha1("/".join(map(str, parts)).encode()).hexdigest()


def synthetic_tasks(n: int, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    return [{"id": i + 1, "domain": rng.choice(DOMAINS), "defects": rng.choice((1, 1, 2, 3, 4))}
            for i in range(n)]


def synthetic_skill(seed: int = 7) -> dict:
    """Each vendor is strong in some areas and weak in others."""
    rng = random.Random(seed * 31)
    return {(v, d): rng.choice((0.15, 0.35, 0.6, 0.85)) for v in VENDORS for d in DOMAINS}


def _run_task(task, team, skill, cost, elastic, rng, budget) -> dict:
    records, head, defects, spent, minutes = [], None, task["defects"], 0.0, 0
    first = team[0]
    for _ in range(64):
        h = Handover(records)
        if h.stage == AWAITING_CI:
            return {"merged": True, "rounds": h.round + 1, "recruited": len(h.recruits),
                    "usd": spent, "minutes": minutes, "independent": True}
        if h.rejected:
            if elastic and h.can_recruit():
                vendor = choose_recruit(h.history, h.builder or first)
                if vendor and budget.reserve(RECRUIT_RESERVE_USD):
                    records.append(h.recruit_intent(vendor))
                    continue
            return {"merged": False, "rounds": h.round + 1, "recruited": len(h.recruits),
                    "usd": spent, "minutes": minutes, "independent": True}
        builder = h.builder or first
        order = [builder] + [v for v in team if v != builder]
        used = {v for _, v, _ in h.touches}
        vendor = next(v for v in order if v not in used)
        intent = h.next_intent(vendor, f"peer-{vendor}")
        records.append(intent)
        spent += cost[vendor]
        budget.charge(cost[vendor])
        minutes += STAGE_MINUTES
        if h.stage == READY:
            # Each remaining defect is fixed with the builder's skill in this
            # area; the full review history (recruits) makes fixes likelier.
            p = skill[(vendor, task["domain"])] + (0.25 if h.recruits else 0.0)
            defects = sum(1 for _ in range(defects) if rng.random() >= p)
            head = _sha(task["id"], len(records))
            records.append({**intent, "action": "passed", "result": head, "tests_passed": True})
        elif defects and rng.random() < 0.95:  # an independent reviewer finds it
            records.append({**intent, "action": "rejected", "findings": f"{defects} defect(s)"})
        else:
            records.append({**intent, "action": "passed", "result": head, "tests_passed": True})
    raise RuntimeError("simulated task did not settle")


class _Budget:
    def __init__(self, cap):
        self.cap, self.spent, self.reserved = cap, 0.0, 0.0

    def reserve(self, usd) -> bool:
        if self.cap is not None and self.spent + self.reserved + usd > self.cap:
            return False
        self.reserved += usd
        return True

    def charge(self, usd):
        self.spent += usd
        self.reserved = max(0.0, self.reserved - usd)

    def release(self, usd):
        self.reserved = max(0.0, self.reserved - usd)


def simulate(tasks: int = 60, *, elastic: bool = True, ceiling: int = MAX_TEAMS,
             weekly_usd: float | None = None, seed: int = 7) -> dict:
    """Drain a synthetic queue. ``elastic=False`` is the fixed pipeline: one
    team of three agents, no recruitment."""
    rng = random.Random(seed)
    skill = synthetic_skill(seed)
    cost = {"openai": 0.45, "anthropic": 0.40, "google": 0.30}
    budget = _Budget(weekly_usd)
    queue = synthetic_tasks(tasks, seed)
    width = plan(len(queue), weekly_usd, ceiling)["teams"] if elastic else 1
    lanes = [0] * max(1, width)  # minutes of work per concurrently running team
    outcomes, deferred, peak = [], 0, 0
    for task in queue:
        if not budget.reserve(TASK_RESERVE_USD):
            deferred += 1
            continue
        shift = task["id"] % 3  # flat team: roles rotate with the task
        team = list(VENDORS[shift:] + VENDORS[:shift])
        result = _run_task(task, team, skill, cost, elastic, rng, budget)
        budget.release(TASK_RESERVE_USD)
        lane = lanes.index(min(lanes))
        lanes[lane] += result["minutes"]
        outcomes.append(result)
        peak = max(peak, min(len(lanes), len(outcomes)) * AGENTS_PER_TEAM)
    merged = [o for o in outcomes if o["merged"]]
    spent = sum(o["usd"] for o in outcomes)
    return {
        "mode": "elastic" if elastic else "fixed three-agent pipeline",
        "tasks": tasks, "teams": len(lanes), "peak_agents": peak,
        "merged": len(merged), "needs_human": len(outcomes) - len(merged),
        "deferred_for_budget": deferred,
        "recruitments": sum(o["recruited"] for o in outcomes),
        "rescued_by_recruit": sum(1 for o in merged if o["recruited"]),
        "max_rounds_used": max((o["rounds"] for o in outcomes), default=0),
        "round_bound": MAX_ROUNDS + MAX_RECRUITS * RECRUIT_ROUNDS,
        "hours_to_drain": round(max(lanes) / 60, 1),
        "usd": round(spent, 2),
        "usd_per_merged_task": round(spent / len(merged), 2) if merged else None,
        "within_budget": weekly_usd is None or budget.spent <= weekly_usd + 1e-9,
    }


if __name__ == "__main__":
    import json
    for args in ({"elastic": False}, {"elastic": True, "ceiling": 1},
                 {"elastic": True, "ceiling": 3}, {"elastic": True, "ceiling": 10},
                 {"elastic": True}):
        print(json.dumps(simulate(**args)))
