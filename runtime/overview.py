"""Read-only Control Tower overview built only from an existing Tower snapshot."""
from __future__ import annotations

from datetime import datetime, timezone

BLOCKING = {"needs-human", "hold"}


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def build_overview(snapshot, weekly_cap_usd=None, now=None):
    now = _num(now) if _num(now) is not None else _num(snapshot.get("observed_at"))
    today = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d") if now is not None else None
    agents, blockers = [], []
    counts = {"queued": 0, "in_progress": 0, "completed_today": 0 if today else None, "blocked": 0}
    completed = 0
    week = []
    for project in snapshot.get("projects", []):
        repo = project.get("repository") or project.get("name")
        for worker in project.get("workers", []):
            if worker.get("availability") == "busy" and worker.get("finished_at") is None:
                agents.append({"agent": worker.get("agent_id"), "model": worker.get("model"),
                               "function": worker.get("function"), "task": worker.get("task")})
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
            if today and any(str(pr.get("merged") or "")[:10] == today for pr in task.get("prs") or ()):
                counts["completed_today"] += 1
        completed += sum(1 for t in project.get("tasks", []) if t.get("status") == "merged")
        days = (project.get("metrics") or {}).get("days") or []
        for d in days[-7:]:
            value = _num((((d.get("usage") or {}).get("cost")) or {}).get("value"))
            if value is not None:
                week.append(value)
    week_usd = round(sum(week), 8) if week else None
    per_task = round(week_usd / completed, 8) if week_usd is not None and completed else None
    return {"active_agents": agents, "tasks": counts, "blockers": blockers,
            "spend": {"week_usd": week_usd, "weekly_cap_usd": _num(weekly_cap_usd),
                      "per_completed_task_usd": per_task}}
