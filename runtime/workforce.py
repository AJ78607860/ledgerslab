"""Elastic workforce: how many agent teams run, and who is recruited when a
team is stuck.

A *team* is the three-vendor cycle for one task (a builder, an independent
improver and an independent verifier). The workforce grows and shrinks with
the queue. A role assignment is not a running process. The offline planner
accepts any queue length. Live callers supply their approved execution window.
Spending is task-based. Every task gets its own budget, sized to the task
(``task_budget``): small, medium or large by its ``size:`` label or by how
much the issue asks for, or an explicit ``Budget: $N`` line. Every model call
for the task is charged against it, across runs (each signed stage outcome
records its cost), and a builder is recruited only while a share of it is
still unspent. The weekly figure is only an outer safety ceiling: a team
starts only when its task budget fits under it next to the other running
teams'. The OpenRouter key's own limit stays the hard cap on every call.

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
import re

from .handover import BUDGET_LINE, MAX_ROUNDS, MAX_RECRUITS, RECRUIT_ROUNDS, Handover
from .store import AWAITING_CI, READY, REDTEAM

AGENTS_PER_TEAM = 3
MAX_TEAMS = 100  # Existing live executor window, independent of logical demand.
# Spending is per task. Each task's budget follows its size: enough for every
# review round and one recruited builder. Live reference: a small docs task
# cost about $0.30; a three-round API task about $5.40.
TASK_BUDGETS = {"small": 5.0, "medium": 15.0, "large": 40.0}
MAX_TASK_USD = 1000.0     # an explicit "Budget: $N" line in the issue is capped here
RECRUIT_SHARE = 0.4       # a recruit needs this share of the task budget still unspent
TASK_RESERVE_USD = TASK_BUDGETS["medium"]  # simulation default
RECRUIT_RESERVE_USD = TASK_RESERVE_USD * RECRUIT_SHARE
_BUDGET_LINE = BUDGET_LINE  # one pattern: the journal scope sets aside what this reads
_ITEM = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+", re.M)


def task_size(issue: dict) -> str:
    """small, medium or large: a ``size:`` label if present, otherwise from
    how much the issue asks for (length and number of listed items)."""
    labels = {str((label or {}).get("name", "")).lower() for label in issue.get("labels") or []
              if isinstance(label, dict)}
    for size in TASK_BUDGETS:
        if f"size:{size}" in labels:
            return size
    body = issue.get("body") or ""
    items = len(_ITEM.findall(body))
    if len(body) < 800 and items <= 3:
        return "small"
    if len(body) < 3000 and items <= 10:
        return "medium"
    return "large"


def task_budget(issue: dict) -> float:
    """The task's own budget in USD. A ``Budget: $N`` line in the (trusted,
    digest-approved) issue body overrides the size estimate, up to the cap."""
    match = _BUDGET_LINE.search(issue.get("body") or "")
    if match:
        return min(float(match.group(1)), MAX_TASK_USD) or TASK_BUDGETS["small"]
    return TASK_BUDGETS[task_size(issue)]


def plan(budgets: list[float] | int, weekly_usd: float | None, ceiling: int | None = None,
         spent_usd: float = 0.0) -> dict:
    """Price queue demand in order. Live callers must supply their execution window.

    This is an estimate only. Admission still requires a real spend reservation.
    The legacy agents field counts planned roles, never observed workers.
    """
    queued = budgets if type(budgets) is int else len(budgets)
    if queued < 0 or (ceiling is not None and (type(ceiling) is not int or ceiling < 0)):
        raise ValueError("invalid queue size or capacity")
    if not math.isfinite(spent_usd) or spent_usd < 0 or (
            weekly_usd is not None and (not math.isfinite(weekly_usd) or weekly_usd < 0)):
        raise ValueError("invalid spend or weekly budget")
    window = queued if ceiling is None else min(ceiling, queued)
    room = None if weekly_usd is None else weekly_usd - spent_usd
    demand = reserved = total = 0
    for i in range(queued):
        usd = TASK_RESERVE_USD if type(budgets) is int else budgets[i]
        if not math.isfinite(usd) or usd < 0:
            raise ValueError("invalid task budget")
        if room is not None and total + usd > room:
            break
        total += usd
        demand += 1
        if demand <= window:
            reserved = total
    teams = min(demand, window)
    return {"teams": teams, "agents": teams * AGENTS_PER_TEAM,
            "reserved_usd": round(reserved, 2), "queued": queued,
            "budget_limited": demand < window, "affordable_tasks": demand,
            "waiting_for_capacity": demand - teams, "deferred_in_order": queued - demand}


def execution_window(found: dict, weekly_usd: float | None, capacity: int) -> dict:
    """Offer one ordered batch to either executor. Re-discover before the next.

    Only task ids leave discovery. Never use a saved tail as authority to run.
    Zero cost finalisation uses a slot too. The live spend gate remains mandatory.
    """
    if found.get("stopped") or not found.get("on", True):
        return {**found, "tasks": [], "teams": 0}
    if type(capacity) is not int or not 0 <= capacity <= MAX_TEAMS:
        raise ValueError("invalid executor window")
    tasks = list(dict.fromkeys(found["tasks"]))
    # Discovery assigns zero only to already merged work. Finalising these
    # issues can unblock dependencies even if no further builds fit.
    tasks.sort(key=lambda n: found["budgets"][str(n)] != 0)
    costs = [found["budgets"][str(n)] for n in tasks]
    sizing = plan(costs, weekly_usd, capacity)
    count = sizing["teams"]
    boundary = sizing["affordable_tasks"]
    return {**found, "tasks": tasks[:count], "teams": count, "workforce": sizing,
            "deferred_for_capacity": tasks[count:boundary],
            "deferred_for_budget": tasks[boundary:]}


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
    tasks = []
    for i in range(n):
        defects = rng.choice((1, 1, 2, 3, 4))
        size = "small" if defects == 1 else "medium" if defects < 4 else "large"
        tasks.append({"id": i + 1, "domain": rng.choice(DOMAINS), "defects": defects,
                      "budget": TASK_BUDGETS[size]})
    return tasks


def synthetic_skill(seed: int = 7) -> dict:
    """Each vendor is strong in some areas and weak in others."""
    rng = random.Random(seed * 31)
    return {(v, d): rng.choice((0.15, 0.35, 0.6, 0.85)) for v in VENDORS for d in DOMAINS}


def vendor_next(h, team, first):
    builder = h.builder or first
    used = h.excluded(h.stage)
    return next(v for v in [builder] + [v for v in team if v != builder] if v not in used)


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
                if vendor and task["budget"] - spent >= RECRUIT_SHARE * task["budget"]:
                    records.append(h.recruit_intent(vendor, _sha(task["id"], "base")))
                    continue
            return {"merged": False, "rounds": h.round + 1, "recruited": len(h.recruits),
                    "usd": spent, "minutes": minutes, "independent": True}
        if spent + cost[vendor_next(h, team, first)] > task["budget"]:
            return {"merged": False, "rounds": h.round + 1, "recruited": len(h.recruits),
                    "usd": spent, "minutes": minutes, "independent": True}
        vendor = vendor_next(h, team, first)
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
        elif h.stage == REDTEAM:
            # The red team breaks half of what slipped past the reviewer.
            if defects and rng.random() < 0.5:
                records.append({**intent, "action": "rejected", "tests_passed": False,
                                "findings": f"{defects} defect(s)",
                                "attack": {"tests/redteam/test_edge.py": "def test_edge(): ..."}})
            else:
                records.append({**intent, "action": "passed", "result": head,
                                "tests_passed": True, "redteam": "held"})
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

    def charge(self, usd):  # spend comes out of the task's reservation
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
    capacity = ceiling if elastic else min(1, ceiling)
    width = plan([t["budget"] for t in queue], weekly_usd, capacity)["teams"]
    lanes = [0] * width
    outcomes, deferred, peak, over = [], 0, 0, 0
    for task in queue:
        if not lanes:
            deferred = len(queue) if capacity else 0
            break
        if not budget.reserve(task["budget"]):
            deferred += 1
            continue
        shift = task["id"] % 3  # flat team: roles rotate with the task
        team = list(VENDORS[shift:] + VENDORS[:shift])
        result = _run_task(task, team, skill, cost, elastic, rng, budget)
        budget.release(task["budget"] - result["usd"])
        lane = lanes.index(min(lanes))
        lanes[lane] += result["minutes"]
        outcomes.append(result)
        over += result["usd"] > task["budget"] + 1e-9
        peak = max(peak, min(len(lanes), len(outcomes)) * AGENTS_PER_TEAM)
    merged = [o for o in outcomes if o["merged"]]
    spent = sum(o["usd"] for o in outcomes)
    return {
        "mode": "elastic" if elastic else "fixed three-agent pipeline",
        "tasks": tasks, "teams": len(lanes), "peak_agents": peak,
        "merged": len(merged), "needs_human": len(outcomes) - len(merged),
        "deferred_for_budget": deferred,
        "deferred_for_capacity": 0 if capacity else len(queue),
        "recruitments": sum(o["recruited"] for o in outcomes),
        "rescued_by_recruit": sum(1 for o in merged if o["recruited"]),
        "max_rounds_used": max((o["rounds"] for o in outcomes), default=0),
        "round_bound": MAX_ROUNDS + MAX_RECRUITS * RECRUIT_ROUNDS,
        "hours_to_drain": round(max(lanes, default=0) / 60, 1),
        "usd": round(spent, 2),
        "usd_per_merged_task": round(spent / len(merged), 2) if merged else None,
        "within_budget": weekly_usd is None or budget.spent <= weekly_usd + 1e-9,
        "tasks_over_their_budget": over,
    }


if __name__ == "__main__":
    import json
    for args in ({"elastic": False}, {"elastic": True, "ceiling": 1},
                 {"elastic": True, "ceiling": 3}, {"elastic": True, "ceiling": 10},
                 {"elastic": True}):
        print(json.dumps(simulate(**args)))
