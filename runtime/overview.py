"""Read-only Control Tower overview built only from an existing Tower snapshot."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import re

from .pilot_spend import VENDORS
from .policy import broken_model

BLOCKING = {"needs-human", "hold"}


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


USAGE_FIELDS = (("input_tokens", "input"), ("output_tokens", "output"), ("cost_usd", "cost"))


def _usage_value(worker, name):
    return _num(((worker.get("usage") or {}).get(name) or {}).get("value"))


def _cohorts(workers):
    """One entry per (agent, model, function) from the snapshot's worker
    runs. A usage total is null when no run in the cohort reported it."""
    groups = {}
    for worker in workers:
        key = (worker.get("agent_id"), worker.get("model"), worker.get("function"))
        entry = groups.get(key)
        if entry is None:
            entry = groups[key] = {
                "agent": key[0], "model": key[1], "function": key[2], "runs": 0,
                "completed_runs": 0, "active_seconds": None,
                **{field: None for field, _ in USAGE_FIELDS}, "usage_reported_runs": 0}
        entry["runs"] += 1
        if worker.get("finished_at") is not None:
            entry["completed_runs"] += 1
        seconds = _num(worker.get("active_seconds"))
        if seconds is not None:
            entry["active_seconds"] = round((entry["active_seconds"] or 0) + seconds, 8)
        reported = False
        for field, name in USAGE_FIELDS:
            value = _usage_value(worker, name)
            if value is not None:
                entry[field] = round((entry[field] or 0) + value, 8)
                reported = True
        entry["usage_reported_runs"] += reported
    return sorted(groups.values(), key=lambda e: tuple(str(v or "") for v in (
        e["agent"], e["model"], e["function"])))


def _stalled(repo, tasks, workers):
    """Open running tasks whose latest worker run has gone stale: a
    read-only diagnosis, nothing is retried or reassigned."""
    latest = {}
    for worker in workers:
        task = worker.get("task")
        started = _num(worker.get("started_at"))
        current = latest.get(task)
        if current is None or (started or 0) >= (_num(current.get("started_at")) or 0):
            latest[task] = worker
    stalled = []
    for task in tasks:
        status = task.get("status")
        if task.get("state") == "closed" or status not in ("running", "in progress"):
            continue
        key = task.get("key") or f"{repo}#{task.get('number')}"
        worker = latest.get(key)
        if worker is None or worker.get("availability") != "stale":
            continue
        stalled.append({"issue": key, "agent": worker.get("agent_id"),
                        "last_heartbeat_at": _num(worker.get("heartbeat_at")), "status": status})
    return stalled


_HEAD = re.compile(r"[0-9a-f]{40}")
_STAGES = {"review:1": "review", "redteam": "red team", "review:2": "verification"}


def _signed_usd(value):
    """A signed stage cost already on the outcome, or None. No new charge."""
    usd = _num(value)
    if usd is None or not 0 <= usd < 1e6:
        return None
    return float(usd)


def _stage_code(item: dict) -> str:
    raw = item.get("reason") if item.get("reason") else item.get("failure")
    return raw if isinstance(raw, str) else ""


def review_incidents(outcomes) -> list[dict]:
    """One unverified candidate per repeated empty or unreadable review.

    Built only from live_pilot stage outcomes. Reply text, issue text and
    file paths are omitted: an empty review is not a code defect, and nothing
    here is retried, dispatched or charged.
    """
    grouped: dict[tuple, list] = {}
    order = []
    for item in outcomes or []:
        if not isinstance(item, dict) or item.get("action") not in (None, "failed"):
            continue
        if not broken_model(_stage_code(item)):
            continue
        stage, vendor, head = item.get("stage"), item.get("vendor"), item.get("head")
        if not isinstance(stage, str) or stage not in _STAGES:
            continue
        if not isinstance(vendor, str) or vendor not in VENDORS:
            continue
        if not isinstance(head, str) or not _HEAD.fullmatch(head):
            continue
        issue = item.get("issue")
        issue_no = issue if type(issue) is int and issue > 0 else None
        key = (issue_no, stage, vendor, head)
        if key not in grouped:
            order.append(key)
            grouped[key] = []
        grouped[key].append(item)
    candidates = []
    for issue_no, stage, vendor, head in order:
        broken = grouped[(issue_no, stage, vendor, head)]
        costs = [_signed_usd(item.get("usd")) for item in broken]
        priced = [c for c in costs if c is not None]
        if len(priced) == len(costs) and priced:
            coverage = "full"
        elif priced:
            coverage = "partial"
        else:
            coverage = "none"
        references = []
        reply_counts = []
        for item in broken:
            ref = {"stage": stage, "head": head, "vendor": vendor}
            attempt = item.get("attempt")
            if type(attempt) is int and attempt > 0:
                ref["attempt"] = attempt
            evidence_id = item.get("id")
            if type(evidence_id) is int:
                ref["id"] = evidence_id
            references.append(ref)
            counts = item.get("unreadable")
            count = counts.get("empty") if isinstance(counts, dict) else None
            if type(count) is int and 0 <= count <= 100:
                reply_counts.append(count)
        word = "attempt" if len(broken) == 1 else "attempts"
        who = f"Task #{issue_no} " if issue_no else "A check "
        text = (f"{who}at {head[:12]} had {len(broken)} failed {_STAGES[stage]} "
                f"{word} with unreadable replies from {vendor}. "
                f"Cost coverage {coverage}. "
                "The failure gave no verdict on the code.")
        evidence = {"head": head, "outcome": "checks-exhausted", "stage": stage,
                    "vendor": vendor, "attempts": len(broken),
                    "priced_attempts": len(priced),
                    "usd": round(sum(priced), 6) if len(priced) == len(costs) else None,
                    "cost_coverage": coverage, "references": references}
        if issue_no:
            evidence["issue"] = issue_no
        if reply_counts:
            evidence["empty_replies"] = reply_counts
        candidates.append({"text": text, "kind": "failure", "status": "unverified",
                           "confidence": 0.5, "applies_to": [], "evidence": evidence})
    return candidates


def _add_proposal(group, kind, issue, title, reason, number=None):
    if issue in group:
        return
    if number is None and issue:
        suffix = issue.rpartition("#")[2]
        number = suffix if suffix.isdecimal() else None
    group[issue] = {"kind": kind, "issue": issue,
                    "title": f"{title} #{number}" if number is not None else None,
                    "reason": reason}


UNOBSERVED = ("not authorised", "unavailable")


def build_overview(snapshot, weekly_cap_usd=None, now=None):
    now = _num(now) if _num(now) is not None else _num(snapshot.get("observed_at"))
    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d") if now is not None else None
    agents, blockers, workforce = [], [], []
    unblock, stalled_proposals, retry_limit = {}, {}, {}
    counts = {"queued": 0, "in_progress": 0, "completed_today": 0 if today else None, "blocked": 0}
    completed = 0
    week, workers_seen, stalled = [], [], []
    # Task counts are known only if at least one project's tasks were read from
    # GitHub (now or from a cached copy). Otherwise they are unknown, not zero.
    tasks_observed = False
    for project in snapshot.get("projects", []):
        repo = project.get("repository") or project.get("name")
        workers = project.get("workers")
        if project.get("workers_observed") is False:
            workers = None
        if project.get("status") not in UNOBSERVED:
            tasks_observed = True
        workers_seen.extend(workers or [])
        stalled.extend(_stalled(repo, project.get("tasks", []), workers or []))
        busy_runs, busy_agents = 0, set()
        for worker in workers or []:
            if worker.get("availability") == "busy" and worker.get("finished_at") is None:
                agent_id = worker.get("agent_id")
                busy_runs += 1
                if isinstance(agent_id, str) and agent_id.strip():
                    busy_agents.add(agent_id)
                agents.append({"agent": agent_id, "model": worker.get("model"),
                               "function": worker.get("function"), "task": worker.get("task")})
        workforce.append({"project": project.get("name") or repo,
                          "busy_runs": busy_runs if workers is not None else None,
                          "busy_agents": len(busy_agents) if workers is not None else None})
        for task in project.get("tasks", []):
            status = task.get("status")
            if status == "queued":
                counts["queued"] += 1
            elif status in ("running", "in progress"):
                counts["in_progress"] += 1
            labels = set(task.get("labels") or ())
            if task.get("state") == "open" and "agent-task" in labels and labels & BLOCKING:
                counts["blocked"] += 1
                blockers.append({"issue": task.get("key") or f"{repo}#{task.get('number')}",
                                 "reason": ", ".join(sorted(labels & BLOCKING))})
            if task.get("state") == "open":
                number = task.get("number")
                issue = task.get("key") or (f"{repo}#{number}" if repo and number is not None else None)
                if {"agent-task", "needs-human"} <= labels:
                    _add_proposal(unblock, "unblock", issue, "Review or split",
                                  ", ".join(sorted(labels & BLOCKING)), number)
                if status == "failed":
                    _add_proposal(retry_limit, "retry-limit", issue, "Rewrite or split",
                                  "retry limit reached", number)
            if today and any(str(pr.get("merged") or "")[:10] == today for pr in task.get("prs") or ()):
                counts["completed_today"] += 1
        completed += sum(1 for t in project.get("tasks", []) if t.get("status") == "merged")
        days = (project.get("metrics") or {}).get("days") or []
        for d in days[-7:]:
            value = _num((((d.get("usage") or {}).get("cost")) or {}).get("value"))
            if value is not None:
                week.append(value)
    for entry in stalled:
        issue = entry["issue"]
        if issue.endswith("#None"):
            issue = None
        _add_proposal(stalled_proposals, "stalled", issue, "Investigate stalled",
                      {"agent": entry["agent"], "last_heartbeat_at": entry["last_heartbeat_at"]})
    activity = (
        value
        for worker in workers_seen
        for field in ("heartbeat_at", "finished_at")
        for value in (_num(worker.get(field)),)
        if value is not None and (not isinstance(value, float) or math.isfinite(value))
    )
    if not tasks_observed:
        counts.update(queued=None, in_progress=None, blocked=None, completed_today=None)
    queue = {"queued": counts["queued"], "in_progress": counts["in_progress"],
             "idle": (counts["queued"] == 0 and counts["in_progress"] == 0) if tasks_observed else None,
             "last_agent_activity_at": max(activity, default=None)}
    week_usd = round(sum(week), 8) if week else None
    per_task = round(week_usd / completed, 8) if week_usd is not None and completed else None
    return {"active_agents": agents, "tasks": counts, "queue": queue, "blockers": blockers,
            "spend": {"week_usd": week_usd, "weekly_cap_usd": _num(weekly_cap_usd),
                      "per_completed_task_usd": per_task},
            "cohorts": _cohorts(workers_seen), "stalled": stalled,
            "workforce_by_project": workforce,
            "proposals": [*unblock.values(), *stalled_proposals.values(), *retry_limit.values()]}
