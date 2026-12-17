"""Projects (settings per connected repository) and starting a planned mission.

The founder approved the screens on 17 Dec 2026 (canvas "Ledger's Lab: projects
and missions screens"). Synthetic accounts and repositories only.
"""
import json
import sqlite3

import pytest

from runtime.jarvis_missions import QUEUED_NOTE, MissionsError, estimate
from runtime.missions import MissionStore
from runtime.project_settings import ProjectSettings, ready_to_start, validate, SettingsError
from runtime.tenancy import TenantError, tenant_paths
from tests.test_jarvis import FakeApp, make_missions, server  # noqa: F401  (fixture)

NOW = 1_800_000_000.0


def ready_submit(client, registry, iid, repository, text, actor, state_root, max_tasks):
    plan = {"repository": repository, "intents": ["clear_backlog", "build_next"], "idle": False,
            "writes_allowed": True, "clarifications": [], "governance_gaps": [],
            "tasks": [{"id": "t1", "kind": "improve", "ref": 12, "phase": "clear_backlog",
                       "depends_on": [], "reason": "review"},
                      {"id": "t2", "kind": "build", "ref": 14, "phase": "build_next",
                       "depends_on": ["t1"], "reason": "next feature"}]}
    mid = MissionStore(tenant_paths(state_root, iid)["missions"]).submit(repository, text, actor, plan)
    return {"mission": mid, "plan": plan}


def missions(tmp_path, submit=ready_submit):
    m, registry, events = make_missions(tmp_path)
    m._submit = submit
    m.sync("op")
    return m, registry, events


# ---- settings ---------------------------------------------------------------

def test_settings_are_validated_and_never_made_up():
    assert validate({"weekly_usd": "25", "base_branch": "main", "enabled": True}) == \
        {"weekly_usd": 25.0, "base_branch": "main", "enabled": True}
    for bad in ({"weekly_usd": 0}, {"weekly_usd": -5}, {"weekly_usd": 5000}, {"weekly_usd": "lots"},
                {"base_branch": "../main"}, {"base_branch": "a b"}, {"enabled": "yes"},
                {"merge_to_production": True}):
        with pytest.raises(SettingsError):
            validate(bad)
    assert ready_to_start({"enabled": True, "paused": False, "weekly_usd": None}) == \
        "Set this project's weekly budget first."
    assert "paused" in ready_to_start({"enabled": True, "paused": True, "weekly_usd": 10})
    assert "switched on" in ready_to_start({"enabled": False, "weekly_usd": 10})
    assert ready_to_start({"enabled": True, "paused": False, "weekly_usd": 10}) is None


def test_settings_history_is_append_only(tmp_path):
    s = ProjectSettings(str(tmp_path / "p.db"), clock=lambda: NOW)
    s.update("Acme/App", {"weekly_usd": 20, "enabled": True}, "op")
    s.update("acme/app", {"paused": True}, "op")
    s.update("acme/app", {"paused": True}, "op")                     # no change: no history row
    h = s.history("acme/app")
    assert [x["after"]["paused"] for x in h] == [False, True] and h[0]["before"]["weekly_usd"] is None
    db = sqlite3.connect(str(tmp_path / "p.db"))
    for sql in ("UPDATE project_history SET actor='x'", "DELETE FROM project_history"):
        with pytest.raises(sqlite3.DatabaseError):
            db.execute(sql)


def test_projects_list_connected_repositories_and_settings_need_authorisation(tmp_path):
    m, registry, events = missions(tmp_path)
    [p] = m.projects()
    assert p["repository"] == "acme/app" and p["settings"]["enabled"] is False
    assert "switched on" in p["start_blocked"]
    saved = m.set_project(None, "acme/app", {"weekly_usd": 30, "enabled": True}, "op")
    assert saved["weekly_usd"] == 30.0 and m.projects()[0]["start_blocked"] is None
    with pytest.raises(TenantError):
        m.set_project(7, "acme/other", {"enabled": True}, "op")      # not a repository they chose
    with pytest.raises(MissionsError) as e:
        m.set_project(7, "acme/app", {"weekly_usd": -1}, "op")
    assert e.value.status == 400
    assert "acme" not in json.dumps(events.after(0))                 # the shared stream: no names
    registry.disconnect(7)
    assert all(p["start_blocked"] for p in m.projects())               # disconnected: nothing can start


# ---- estimate and start ------------------------------------------------------

def test_plan_carries_a_budget_cap_not_a_guess(tmp_path):
    m, _, _ = missions(tmp_path)
    out = m.plan(None, "acme/app", "clear the backlog then build", "op")
    assert out["estimate"] == {"tasks": 2, "max_usd": 20.0,
                               "per_task": [{"id": "t1", "max_usd": 5.0}, {"id": "t2", "max_usd": 15.0}]}
    assert estimate({"tasks": []})["max_usd"] == 0


def test_start_needs_a_ready_project_and_records_the_approval(tmp_path):
    m, _, _ = missions(tmp_path)
    out = m.plan(None, "acme/app", "clear the backlog then build", "op")
    with pytest.raises(MissionsError) as e:
        m.start(7, out["mission"], None, "op")                       # project not switched on
    assert e.value.status == 409 and "switched on" in str(e.value)
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 50}, "op")
    with pytest.raises(MissionsError):
        m.start(7, out["mission"], ["t9"], "op")                     # not a task of this plan
    started = m.start(7, out["mission"], ["t1"], "op")
    assert started["state"] == "active" and started["tasks"] == ["t1"]
    assert started["estimate"]["max_usd"] == 5.0 and started["execution"] == QUEUED_NOTE
    got = m.get(7, out["mission"])
    assert got["state"] == "active"
    assert [e["kind"] for e in got["events"]][-2:] == ["approved", "state_active"]
    with pytest.raises(MissionsError) as e:
        m.start(7, out["mission"], None, "op")                       # already active
    assert e.value.status == 409
    assert m.stop(7, out["mission"], "op")["state"] == "stopped"
    assert m.get(7, out["mission"])["state"] == "stopped"


def test_start_refuses_a_plan_that_cannot_write(tmp_path):
    from tests.test_jarvis import fake_submit                        # writes_allowed False
    m, _, _ = missions(tmp_path, submit=fake_submit)
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 50}, "op")
    out = m.plan(None, "acme/app", "clear the backlog", "op")
    with pytest.raises(MissionsError) as e:
        m.start(7, out["mission"], None, "op")
    assert e.value.status == 409 and "isn't ready for agents to write" in str(e.value)


def test_start_and_stop_reject_unknown_or_foreign_missions(tmp_path):
    m, _, _ = missions(tmp_path)
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 50}, "op")
    out = m.plan(None, "acme/app", "clear the backlog", "op")
    for inst, mid in ((99, out["mission"]), (7, "0" * 16), (7, "../../x")):
        with pytest.raises(MissionsError) as e:
            m.start(inst, mid, None, "op")
        assert e.value.status == 404
        with pytest.raises(MissionsError):
            m.stop(inst, mid, "op")


def test_new_routes_are_operator_only(server):
    from tests.test_jarvis import _call
    base, cookie = server
    assert _call(base, "/api/jarvis/projects")[0] == 401
    assert _call(base, "/api/jarvis/projects", headers=cookie)[0] == 404   # missions off in fixture
    anon = {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    for path in ("/api/jarvis/missions/start", "/api/jarvis/missions/stop", "/api/jarvis/projects/settings"):
        assert _call(base, path, "POST", b'{}', anon)[0] == 401
        assert _call(base, path, "POST", b'{}', {**cookie, **anon})[0] == 404
