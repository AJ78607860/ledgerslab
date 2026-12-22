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


def _usage(inp=None, out=None, cost=None):
    return {name: {"value": value, "reported": int(value is not None), "total": 1}
            for name, value in (("input", inp), ("output", out), ("cost", cost))}


def _run(agent, model, function, task, **extra):
    row = {"agent_id": agent, "model": model, "function": function, "task": task,
           "started_at": NOW - 600, "heartbeat_at": NOW - 60, "finished_at": None,
           "availability": "busy", "active_seconds": 540, "usage": _usage()}
    row.update(extra)
    return row


def test_cohorts_group_and_sum_reported_usage():
    snap = {"observed_at": NOW, "projects": [{"repository": "o/r", "tasks": [], "workers": [
        _run("builder", "m1", "build", "o/r#1", finished_at=NOW, active_seconds=100,
             usage=_usage(1000, 200, 0.5)),
        _run("builder", "m1", "build", "o/r#2", active_seconds=50, usage=_usage(500, None, 0.25)),
        _run("reviewer", "m2", "review", "o/r#1", finished_at=NOW, active_seconds=30),
    ]}, {"repository": "o/s", "tasks": [], "workers": [
        _run("builder", "m1", "build", "o/s#9", finished_at=NOW, active_seconds=20,
             usage=_usage(None, 10, None)),
    ]}]}
    cohorts = build_overview(snap)["cohorts"]
    assert cohorts == [
        {"agent": "builder", "model": "m1", "function": "build", "runs": 3, "completed_runs": 2,
         "active_seconds": 170, "input_tokens": 1500, "output_tokens": 210, "cost_usd": 0.75,
         "usage_reported_runs": 3},
        {"agent": "reviewer", "model": "m2", "function": "review", "runs": 1, "completed_runs": 1,
         "active_seconds": 30, "input_tokens": None, "output_tokens": None, "cost_usd": None,
         "usage_reported_runs": 0},
    ]


def test_cohort_usage_is_null_not_zero_when_unreported():
    snap = {"projects": [{"tasks": [], "workers": [
        {"agent_id": "a", "model": "m", "function": "build", "task": "o/r#1"}]}]}
    (cohort,) = build_overview(snap)["cohorts"]
    assert cohort["runs"] == 1 and cohort["completed_runs"] == 0
    assert cohort["active_seconds"] is None and cohort["usage_reported_runs"] == 0
    assert cohort["input_tokens"] is None and cohort["output_tokens"] is None
    assert cohort["cost_usd"] is None
    assert build_overview({"projects": []})["cohorts"] == []


def test_stalled_flags_only_running_tasks_with_a_stale_latest_run():
    tasks = [
        {"key": "o/r#1", "number": 1, "status": "running", "state": "open", "labels": []},
        {"key": "o/r#2", "number": 2, "status": "in progress", "state": "open", "labels": []},
        {"key": "o/r#3", "number": 3, "status": "running", "state": "open", "labels": []},
        {"key": "o/r#4", "number": 4, "status": "queued", "state": "open", "labels": []},
        {"key": "o/r#5", "number": 5, "status": "running", "state": "open", "labels": []},
    ]
    workers = [
        _run("builder", "m", "build", "o/r#1", availability="stale", heartbeat_at=NOW - 3600),
        _run("builder", "m", "build", "o/r#2"),  # healthy
        _run("reviewer", "m", "review", "o/r#4", availability="stale"),  # not running
        # o/r#5: an old stale run superseded by a newer healthy one
        _run("builder", "m", "build", "o/r#5", availability="stale", started_at=NOW - 900),
        _run("reviewer", "m", "review", "o/r#5", started_at=NOW - 120),
    ]
    out = build_overview({"observed_at": NOW, "projects": [
        {"repository": "o/r", "tasks": tasks, "workers": workers}]})
    # o/r#3 has no worker at all: unknown, so not flagged.
    assert out["stalled"] == [{"issue": "o/r#1", "agent": "builder",
                               "last_heartbeat_at": NOW - 3600, "status": "running"}]


def test_stalled_unknown_heartbeat_is_null():
    tasks = [{"key": "o/r#1", "number": 1, "status": "running", "state": "open", "labels": []}]
    workers = [{"agent_id": None, "task": "o/r#1", "availability": "stale", "finished_at": None}]
    out = build_overview({"projects": [{"repository": "o/r", "tasks": tasks, "workers": workers}]})
    assert out["stalled"] == [{"issue": "o/r#1", "agent": None, "last_heartbeat_at": None,
                               "status": "running"}]
    assert build_overview(_snapshot())["stalled"] == []
    assert out["proposals"] == [{"kind": "stalled", "issue": "o/r#1", "title": "Investigate stalled #1",
                                 "reason": {"agent": None, "last_heartbeat_at": None}}]


def test_proposals_order_and_deduplication():
    labels = ["agent-task", "needs-human", "hold"]
    failed = {"number": 1, "state": "open", "status": "failed", "labels": labels}
    running = {"key": "o/r#2", "state": "open", "status": "running", "labels": labels}
    project = {"repository": "o/r", "tasks": [failed, running, failed, running],
               "workers": [_run("builder", "m", "build", "o/r#2", availability="stale")]}
    assert build_overview({"projects": [project]})["proposals"] == [
        {"kind": "unblock", "issue": "o/r#1", "title": "Review or split #1", "reason": "hold, needs-human"},
        {"kind": "unblock", "issue": "o/r#2", "title": "Review or split #2", "reason": "hold, needs-human"},
        {"kind": "stalled", "issue": "o/r#2", "title": "Investigate stalled #2",
         "reason": {"agent": "builder", "last_heartbeat_at": NOW - 60}},
        {"kind": "retry-limit", "issue": "o/r#1", "title": "Rewrite or split #1", "reason": "retry limit reached"},
    ]


def test_proposals_exclude_closed_tasks_and_require_both_unblock_labels():
    tasks = [
        {"number": 1, "state": "closed", "status": "failed", "labels": ["agent-task", "needs-human"]},
        {"number": 2, "state": "closed", "status": "running", "labels": ["agent-task"]},
        {"number": 3, "state": "open", "status": "blocked", "labels": ["needs-human"]},
        {"number": 4, "state": "open", "status": "blocked", "labels": ["agent-task", "hold"]},
    ]
    workers = [_run("builder", "m", "build", "o/r#2", availability="stale")]
    assert build_overview({"projects": [{"repository": "o/r", "tasks": tasks, "workers": workers}]})["proposals"] == []
    assert build_overview({})["proposals"] == []


def test_queue_empty_queued_and_in_progress():
    # Nothing observed: unknown, never "Idle" with zeros (promotion QA, finding 3).
    assert build_overview({})["queue"] == {
        "queued": None, "in_progress": None, "idle": None, "last_agent_activity_at": None}
    assert build_overview({"projects": [{"tasks": []}]})["queue"] == {
        "queued": 0, "in_progress": 0, "idle": True, "last_agent_activity_at": None}
    queued = build_overview({"projects": [{"tasks": [{"status": "queued"}]}]})
    assert queued["queue"] == {"queued": 1, "in_progress": 0, "idle": False, "last_agent_activity_at": None}
    in_prog = build_overview({"projects": [{"tasks": [{"status": "in progress"}]}]})
    assert in_prog["queue"] == {"queued": 0, "in_progress": 1, "idle": False, "last_agent_activity_at": None}


def test_queue_last_agent_activity_across_projects_and_ignores_non_numeric():
    out = build_overview({"projects": [
        {"workers": [{"heartbeat_at": NOW - 300, "finished_at": "not-a-number"},
                     {"heartbeat_at": True, "finished_at": NOW - 100}]},
        {"workers": [{"heartbeat_at": NOW - 50, "finished_at": None},
                     {"heartbeat_at": None, "finished_at": NOW - 200}]},
    ]})
    assert out["queue"]["last_agent_activity_at"] == NOW - 50
    latest_finished = build_overview({"projects": [
        {"workers": [{"heartbeat_at": NOW - 50}]},
        {"workers": [{"heartbeat_at": NOW - 300, "finished_at": NOW - 25}]},
    ]})
    assert latest_finished["queue"]["last_agent_activity_at"] == NOW - 25


def test_queue_distinguishes_unknown_activity_from_zero():
    workers = [{"heartbeat_at": True, "finished_at": "1734550000.0"}]
    snapshot = {"projects": [{"workers": workers}]}
    assert build_overview(snapshot)["queue"]["last_agent_activity_at"] is None
    workers.append({"finished_at": 0.0})
    assert build_overview(snapshot)["queue"]["last_agent_activity_at"] == 0.0


def test_queue_ignores_nan_and_inf():
    nan = float("nan")
    inf = float("inf")
    for field in ("heartbeat_at", "finished_at"):
        for timestamps in ([nan, 5.0], [5.0, nan], [inf, 5.0], [-inf, 5.0]):
            workers = [{field: value} for value in timestamps]
            out = build_overview({"projects": [{"workers": workers}]})
            assert out["queue"]["last_agent_activity_at"] == 5.0
    assert build_overview({"projects": [{"workers": [{"heartbeat_at": nan, "finished_at": inf}]}]})["queue"]["last_agent_activity_at"] is None


def test_unobserved_projects_report_unknown_not_zero():
    """Promotion QA findings 1 and 3: unknown is never shown as zero."""
    out = build_overview({"projects": [
        {"name": "arena", "status": "not authorised", "tasks": [], "workers": [], "workers_observed": False},
        {"name": "ledgerslab", "status": "unavailable", "tasks": [], "workers": [], "workers_observed": False},
    ]})
    assert out["queue"]["queued"] is None and out["queue"]["idle"] is None
    assert out["tasks"]["blocked"] is None and out["tasks"]["in_progress"] is None
    assert [(w["busy_runs"], w["busy_agents"]) for w in out["workforce_by_project"]] == [(None, None)] * 2
    # One observed project makes the counts known; the other stays unknown.
    out = build_overview({"projects": [
        {"name": "arena", "status": "not authorised", "tasks": [], "workers": [], "workers_observed": False},
        {"name": "ledgerslab", "status": "stale", "tasks": [{"status": "queued"}], "workers": []},
    ]})
    assert out["queue"]["queued"] == 1 and out["tasks"]["blocked"] == 0
    assert [(w["busy_runs"], w["busy_agents"]) for w in out["workforce_by_project"]] == [(None, None), (0, 0)]
