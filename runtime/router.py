"""Model router: choose the builder from measured results, not by rotation.

Phase two of the agent economics strategy (docs/agent-economics.md). Until
now the team's builder was picked by rotating on the issue number, so a model
that kept failing got its share of builds regardless, and nothing measured
went into the choice. The router reads the signed stage records of recent
tasks (``runtime/economics.read_records``) and, for the first build of a task:

- **benches** a vendor whose builds keep failing because its model stopped
  working (``broken_model``): at least ``BENCH_MIN`` recent build attempts, half
  or more of them broken. A benched vendor still reviews (the three-vendor
  rules need it), but goes last among the candidates for the first review;
- otherwise **prefers** the vendor with the lowest expected cost per passed
  build: (its build spend + a prior) / (its passed builds + a prior), so a
  vendor with little data is neither favoured nor written off;
- **explores**: every ``EXPLORE_EVERY``-th task, and whenever there is too
  little data, it keeps the old rotation, so every vendor goes on being
  measured.

It only orders preferences. The independence rules, attempts, failover and
every gate are unchanged: no vendor ever reviews, attacks or verifies a change
it wrote. An operator's ``agent:<vendor>`` label still wins.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .agent_definition import current
from .policy import READY, broken_model

# The routing table's settings are part of the versioned agent definition
# (agents/routing.json).
_ROUTING = current().routing
WINDOW = _ROUTING["window"]                # recent agent tasks read
MIN_ATTEMPTS = _ROUTING["min_attempts"]    # build attempts needed before routing at all
BENCH_MIN = _ROUTING["bench_min"]          # a vendor's build attempts needed before it can be benched
BENCH_SHARE = _ROUTING["bench_share"]      # share of broken build attempts that benches a vendor
EXPLORE_EVERY = _ROUTING["explore_every"]  # every Nth task keeps the rotation, to keep measuring
PRIOR_WEIGHT = _ROUTING["prior_weight"]    # pseudo-builds of the overall average added to each vendor


@dataclass
class VendorStats:
    attempts: int = 0
    passed: int = 0
    broken: int = 0
    usd: float = 0.0

    def as_dict(self) -> dict:
        return {"attempts": self.attempts, "passed": self.passed, "broken": self.broken,
                "usd": round(self.usd, 4)}


@dataclass
class Route:
    builder: str | None = None          # preferred first builder, or None to rotate
    avoid: list = field(default_factory=list)  # benched vendors, last for the first review
    reason: str = ""
    stats: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"builder": self.builder, "avoid": list(self.avoid), "reason": self.reason,
                "stats": self.stats}


def build_stats(tasks: dict[int, list[dict]]) -> dict[str, VendorStats]:
    """Settled build attempts per vendor, from verified stage records."""
    stats: dict[str, VendorStats] = {}
    for records in tasks.values():
        for r in records:
            if r.get("stage") != READY or r.get("action") not in ("passed", "failed"):
                continue
            vendor = r.get("vendor")
            if not isinstance(vendor, str) or not vendor:
                continue
            s = stats.setdefault(vendor, VendorStats())
            s.attempts += 1
            try:
                usd = max(0.0, float(r.get("usd") or 0.0))
            except (TypeError, ValueError):
                usd = 0.0
            s.usd += usd
            if r["action"] == "passed":
                s.passed += 1
            elif broken_model(r.get("reason")):
                s.broken += 1
    return stats


def route(stats: dict[str, VendorStats], vendors: list[str], issue: int) -> Route:
    """The preferred first builder among ``vendors`` for task ``issue``."""
    team = {v: stats.get(v, VendorStats()) for v in vendors}
    shown = {v: s.as_dict() for v, s in team.items()}
    avoid = sorted(v for v, s in team.items()
                   if s.attempts >= BENCH_MIN and s.broken / s.attempts >= BENCH_SHARE)
    total = sum(s.attempts for s in team.values())
    if total < MIN_ATTEMPTS:
        return Route(None, avoid, f"too little data ({total} build attempts); rotating", shown)
    candidates = [v for v in vendors if v not in avoid]
    if not candidates:
        return Route(None, [], "every vendor is failing; rotating", shown)
    if issue % EXPLORE_EVERY == 0:
        # Exploration still never hands the build to a benched vendor.
        rotated = vendors[issue % len(vendors):] + vendors[:issue % len(vendors)]
        pick = next(v for v in rotated if v not in avoid)
        return Route(pick, avoid, "exploring: rotation keeps every vendor measured", shown)
    passed = sum(s.passed for s in team.values())
    spent = sum(s.usd for s in team.values())
    prior_rate = passed / total if total else 0.5
    prior_cost = spent / total if total else 0.0

    def expected_cost_per_pass(v: str) -> float:
        s = team[v]
        pseudo_passes = PRIOR_WEIGHT * max(prior_rate, 0.05)
        return (s.usd + PRIOR_WEIGHT * prior_cost) / (s.passed + pseudo_passes)

    # Equal expected cost: the vendor with more evidence, then the team's order.
    pick = min(candidates, key=lambda v: (round(expected_cost_per_pass(v), 6),
                                          -team[v].attempts, vendors.index(v)))
    reason = (f"lowest expected cost per passed build: ${expected_cost_per_pass(pick):.2f} "
              f"({team[pick].passed} of {team[pick].attempts} recent builds passed)")
    return Route(pick, avoid, reason, shown)


def recommend(read_task_records, recent_issues: list[int], vendors: list[str],
              issue: int) -> Route:
    """``read_task_records(n)`` returns task ``n``'s verified records. Errors
    never block work: without data the team simply rotates."""
    tasks = {}
    for n in recent_issues[:WINDOW]:
        if n == issue:
            continue
        try:
            tasks[n] = read_task_records(n)
        except Exception:  # unreadable history must not stop a task
            continue
    return route(build_stats(tasks), vendors, issue)
