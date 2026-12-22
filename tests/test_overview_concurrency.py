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


def test_placeholder_lists_are_unobserved_not_zero():
    """Codex QA on #185: the Tower sends [] when the ledger is unreadable or the
    project is not authorised; both must report unknown (None), not 0."""
    unreadable = {"ledger": {"status": "unavailable"}, "projects": [
        {"name": "lab", "repository": "test/lab", "status": "fresh", "workers": []}]}
    assert build_overview(unreadable)["workforce_by_project"] == [
        {"project": "lab", "busy_runs": None, "busy_agents": None}]

    readable = {"ledger": {"status": "ok"}, "projects": [
        {"name": "lab", "repository": "test/lab", "status": "fresh", "workers": []},
        {"name": "client", "status": "not authorised", "workers": []}]}
    assert build_overview(readable)["workforce_by_project"] == [
        {"project": "lab", "busy_runs": 0, "busy_agents": 0},
        {"project": "client", "busy_runs": None, "busy_agents": None}]


def test_real_tower_snapshot_without_a_ledger_reports_unknown(tmp_path):
    from tests.test_tower import Reader, make_tower
    snap = make_tower(str(tmp_path / "missing.db"), Reader()).snapshot()
    assert snap["ledger"]["status"] == "unavailable"
    rows = build_overview(snap)["workforce_by_project"]
    assert rows and all(r["busy_runs"] is None and r["busy_agents"] is None for r in rows)
