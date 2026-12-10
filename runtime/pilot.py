"""Read-only pilot against a private repository through a GitHub App.

Two phases:
1. Backlog metrics: aggregate PR counts, ages and review/CI states. No paid
   calls. Output contains numbers only.
2. Optional independent reviews by three model vendors, within the budget in
   LEDGERSLAB_BUDGET. Verdicts are kept locally; nothing is written to the
   repository. Public output is limited to aggregate counts and costs.
"""
from __future__ import annotations

import asyncio
import statistics
import time
from datetime import datetime, timezone

from .budget import Budget
from .dispatcher import Dispatcher, blocked_tasks
from .events import apply, normalise, pr_key
from .github_app import InstallationClient
from .peers import make_peers
from .providers import Provider
from .store import Store


def _age_days(ts: str, now: float) -> float:
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    return (now - t) / 86400


def _pct(values, q):
    if not values:
        return None
    values = sorted(values)
    return round(values[min(len(values) - 1, int(q * len(values)))], 1)


def open_prs(client: InstallationClient, repo: str, limit: int = 200) -> list[dict]:
    prs, page = [], 1
    while len(prs) < limit:
        batch = client.get(f"{client.repo_path(repo)}/pulls?state=open&per_page=100&page={page}")
        prs.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return prs[:limit]


def ci_conclusions(client: InstallationClient, repo: str, sha: str) -> list[tuple[str, str]]:
    data = client.get(f"{client.repo_path(repo)}/commits/{sha}/check-runs?per_page=100")
    out = []
    for run in data.get("check_runs", []):
        if run.get("status") == "completed":
            out.append((f"check:{run['name']}", run.get("conclusion") or "failure"))
        else:
            out.append((f"check:{run['name']}", "pending"))
    return out


def backlog_metrics(client: InstallationClient, repo: str, detail_limit: int = 30,
                    now: float | None = None) -> dict:
    now = time.time() if now is None else now
    prs = open_prs(client, repo)
    ages = [_age_days(p["created_at"], now) for p in prs]
    idle = [_age_days(p["updated_at"], now) for p in prs]
    m = {"open_prs": len(prs), "draft_prs": sum(1 for p in prs if p.get("draft")),
         "age_days_median": round(statistics.median(ages), 1) if ages else None,
         "age_days_p90": _pct(ages, 0.9),
         "idle_days_median": round(statistics.median(idle), 1) if idle else None,
         "detail_sampled": 0, "approved": 0, "changes_requested": 0, "unreviewed": 0,
         "ci_green": 0, "ci_red": 0, "ci_pending_or_missing": 0,
         "first_review_delay_days_median": None}
    delays = []
    for p in sorted(prs, key=lambda p: p["created_at"])[:detail_limit]:
        m["detail_sampled"] += 1
        reviews = client.get(f"{client.repo_path(repo)}/pulls/{p['number']}/reviews?per_page=100")
        states = [r.get("state") for r in reviews]
        if "CHANGES_REQUESTED" in states:
            m["changes_requested"] += 1
        elif "APPROVED" in states:
            m["approved"] += 1
        else:
            m["unreviewed"] += 1
        submitted = [r["submitted_at"] for r in reviews if r.get("submitted_at")]
        if submitted:
            delays.append(_age_days(p["created_at"], now) - _age_days(min(submitted), now))
        concl = {c for _, c in ci_conclusions(client, repo, p["head"]["sha"])}
        if not concl or "pending" in concl:
            m["ci_pending_or_missing"] += 1
        elif concl - {"success", "neutral", "skipped"}:
            m["ci_red"] += 1
        else:
            m["ci_green"] += 1
    if delays:
        m["first_review_delay_days_median"] = round(statistics.median(delays), 2)
    return m


def review_pilot(client: InstallationClient, repo: str, providers: list[Provider],
                 budget: Budget, store: Store, max_prs: int = 3, peers: int = 5) -> dict:
    """Run independent read-only reviews on the oldest non-draft PRs."""
    prs = [p for p in open_prs(client, repo) if not p.get("draft")]
    prs = sorted(prs, key=lambda p: p["created_at"])[:max_prs]
    keys = {}
    for p in prs:
        apply(store, normalise("pull_request", {"action": "opened", "pull_request": p}), "pilot")
        key = pr_key(p)
        keys[key] = p["number"]
        for name, concl in ci_conclusions(client, repo, p["head"]["sha"]):
            if concl != "pending":
                store.record_ci(p["head"]["sha"], name, concl, actor="pilot")

    def fetch_diff(key: str) -> str:
        return client.get_text(f"{client.repo_path(repo)}/pulls/{keys[key]}",
                               "application/vnd.github.v3.diff")

    team = make_peers(providers, fetch_diff, count=peers)
    t0 = time.monotonic()
    metrics = asyncio.run(Dispatcher(store, team).run())
    stages = [store.task(k).stage for k in keys]
    return {"prs_reviewed": len(keys), "dispatched": metrics.dispatched,
            "completed_stages": metrics.completed, "errors": metrics.errors,
            "stage_counts": {s: stages.count(s) for s in sorted(set(stages))},
            "blocked_needing_human": len(blocked_tasks(store, team)),
            "estimated_usd": round(budget.spent(), 4), "wall_seconds": round(time.monotonic() - t0, 1),
            "vendors": sorted({p.vendor for p in providers})}
