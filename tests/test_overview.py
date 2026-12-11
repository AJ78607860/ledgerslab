from datetime import datetime, timezone

from runtime.overview import build_overview

NOW = datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc).timestamp()


def _snapshot():
    return {"observed_at": NOW, "projects": [{
        "name": "p", "repository": "o/r",
        "workers": [
            {"agent_id": "a1", "model": "m", "function": "build", "task": "o/r#1",
             "availability": "busy", "finished_at": None},
            {"agent_id": "a2", "model": "m", "function": "build", "task": "o/r#2",
             "availability": "stale", "finished_at": None},
            {"agent_id": "a3", "model": "m", "function": "build", "task": "o/r#3",
             "availability": "unknown", "finished_at": NOW},
        ],
        "tasks": [
            {"key": "o/r#1", "number": 1, "status": "running", "state": "open", "labels": ["agent-task"], "prs": []},
            {"key": "o/r#2", "number": 2, "status": "queued", "state": "open", "labels": ["agent-task"], "prs": []},
            {"key": "o/r#3", "number": 3, "status": "blocked", "state": "open",
             "labels": ["agent-task", "needs-human", "hold"], "prs": []},
            {"key": "o/r#4", "number": 4, "status": "merged", "state": "closed", "labels": ["agent-task"],
             "prs": [{"merged": "2026-05-10T08:00:00Z"}]},
            {"key": "o/r#5", "number": 5, "status": "open", "state": "open", "labels": ["hold"], "prs": []},
        ],
        "metrics": {"days": [{"usage": {"cost": {"value": 1.5}}}, {"usage": {"cost": {"value": 0.5}}}]},
    }]}


def test_fields():
    out = build_overview(_snapshot(), 10)
    assert out["active_agents"] == [{"agent": "a1", "model": "m", "function": "build", "task": "o/r#1"}]
    assert out["tasks"] == {"queued": 1, "in_progress": 1, "completed_today": 1, "blocked": 1}
    assert out["blockers"] == [{"issue": "o/r#3", "reason": "hold, needs-human"}]
    assert out["spend"] == {"week_usd": 2.0, "weekly_cap_usd": 10, "per_completed_task_usd": 2.0}


def test_unknowns_are_null():
    out = build_overview({"projects": [{"tasks": [], "workers": []}]})
    assert out["spend"] == {"week_usd": None, "weekly_cap_usd": None, "per_completed_task_usd": None}
    assert out["tasks"]["completed_today"] is None
    assert out["active_agents"] == [] and out["blockers"] == []


def test_per_task_null_without_completions():
    snap = _snapshot()
    snap["projects"][0]["tasks"] = []
    assert build_overview(snap)["spend"]["per_completed_task_usd"] is None
