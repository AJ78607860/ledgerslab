from runtime.overview import build_overview


def test_workforce_counts_busy_unfinished_runs_and_distinct_agents_per_project():
    def worker(agent_id, availability="busy", finished_at=None):
        return {"agent_id": agent_id, "availability": availability,
                "finished_at": finished_at, "vendor": "synthetic"}

    snapshot = {"projects": [
        {"name": "alpha", "repository": "test/alpha", "workers": [
            worker("a"), worker("b"), worker("a"), worker(None), worker(""),
            worker("finished", finished_at=42), worker("stale", availability="stale"),
        ]},
        {"name": "beta", "repository": "test/beta", "workers": [worker("a")]},
    ]}

    overview = build_overview(snapshot)

    assert overview["workforce_by_project"] == [
        {"project": "alpha", "busy_runs": 5, "busy_agents": 2},
        {"project": "beta", "busy_runs": 1, "busy_agents": 1},
    ]
    assert [row["agent"] for row in overview["active_agents"]] == ["a", "b", "a", None, "", "a"]


def test_workforce_distinguishes_missing_telemetry_from_observed_zero():
    snapshot = {"projects": [
        {"name": "missing"},
        {"name": "null", "workers": None},
        {"repository": "test/empty", "workers": []},
        {"name": "idle", "workers": [{"agent_id": "a", "availability": "idle"}]},
    ]}

    overview = build_overview(snapshot)

    assert overview["workforce_by_project"] == [
        {"project": "missing", "busy_runs": None, "busy_agents": None},
        {"project": "null", "busy_runs": None, "busy_agents": None},
        {"project": "test/empty", "busy_runs": 0, "busy_agents": 0},
        {"project": "idle", "busy_runs": 0, "busy_agents": 0},
    ]
    assert overview["queue"] == {"queued": 0, "in_progress": 0, "idle": True,
                                 "last_agent_activity_at": None}
    assert build_overview({})["workforce_by_project"] == []


def test_empty_worker_lists_report_unknown_unless_observed():
    """An empty worker list means "no busy workers" only when the ledger was
    actually read (workers_observed): unknown is never zero. GitHub staleness
    does not make worker counts unknown, because workers come from the ledger."""
    for project, expected in [
        ({"name": "alpha", "status": "connected", "workers": [], "workers_observed": True}, 0),
        ({"name": "alpha", "status": "connected", "workers": [], "workers_observed": False}, None),
        ({"name": "alpha", "status": "not authorised", "workers": [], "workers_observed": False}, None),
        ({"name": "alpha", "status": "unavailable", "workers": [], "workers_observed": False}, None),
        ({"name": "alpha", "status": "stale", "workers": [], "workers_observed": True}, 0),
        ({"name": "alpha", "workers": None}, None),
    ]:
        row = build_overview({"projects": [project]})["workforce_by_project"][0]
        assert row["busy_runs"] == row["busy_agents"] == expected
