"""Administrator controls: kill switches, models, budgets, persistence, access.

Synthetic data only; no network and no provider calls.
"""
import asyncio
import hashlib
import json
import threading
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest

from runtime.budget import Budget, BudgetRefused
from runtime.control import (ControlBlocked, ControlError, ControlGate, ControlUnavailable,
                             FailClosed, GitHubControlSource, LocalControlStore, apply_change,
                             control_comment, gate_from_env, window_start)
from runtime.control_centre import AdminAuth, ControlCentre
from runtime.dispatcher import Dispatcher, Peer, Result
from runtime.sim import team
from runtime.store import PASS, READY, REVIEW1, Store
from runtime.telemetry import WORKER_RUN_ID
from runtime.tower import Tower, make_handler

REPOS = {"ledgerslab": "synthetic/lab", "caliber": "synthetic/caliber"}
PRICES = {("openrouter", "vendor-a/model-1"): (1_000_000.0, 0.0),  # $1 per input token
          ("openrouter", "vendor-b/model-2"): (1_000_000.0, 0.0)}
MODEL = "openrouter/vendor-a/model-1"
TOKEN = "synthetic-admin-token-for-tests-only"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()


def run(coro):
    return asyncio.run(coro)


def control(tmp_path, *changes):
    store = LocalControlStore(str(tmp_path / "control.db"))
    for change in changes:
        store.update(change, "test", "setup", None)
    return store


def gate(store):
    return ControlGate(store, REPOS, store.record_alert)


def enabled(model=MODEL, **extra):
    return {"model": model, "enabled": True, "confirm": "RESUME", **extra}


def budget(store, control_store, clock=None):
    return Budget(store, None, prices=PRICES, enabled=True, env={}, control=gate(control_store))


# ------------------------------------------------------------ state rules ---

def test_resume_requires_explicit_confirmation_and_reason(tmp_path):
    c = control(tmp_path)
    c.update({"master_stop": True}, "admin", "incident", None)
    with pytest.raises(ControlError, match="RESUME"):
        c.update({"master_stop": False}, "admin", "all clear", None)
    with pytest.raises(ControlError, match="reason"):
        c.update({"master_stop": False, "confirm": "RESUME"}, "admin", " ", None)
    c.update({"master_stop": False, "confirm": "RESUME"}, "admin", "all clear", None)
    assert c.current()[1]["master_stop"] is False
    assert [h["reason"] for h in c.history()][:3] == ["all clear", "incident", "initial state"]


def test_optimistic_concurrency_rejects_stale_edits(tmp_path):
    c = control(tmp_path)
    version, _ = c.current()
    c.update({"llm_stop": True}, "admin-a", "a", version)
    with pytest.raises(ControlError, match="version"):
        c.update({"project": "caliber", "paused": True}, "admin-b", "b", version)


def test_invalid_changes_are_rejected():
    from runtime.control import default_state
    for bad in ({"model": "no-slash", "enabled": True}, {"budget": "overall", "windows": {"week": -1}},
                {"budget": "bogus:x", "windows": {"week": 1}}, {"master_stop": "yes"},
                {"model": MODEL, "fallbacks": ["openrouter/unregistered/x"]},
                {"alerts": {"thresholds": [2]}}, {"unknown": 1}):
        with pytest.raises(ControlError):
            apply_change(default_state(), bad)


def test_state_persists_across_restarts(tmp_path):
    c = control(tmp_path, enabled(), {"budget": "overall", "windows": {"week": 250}},
                {"project": "caliber", "paused": True})
    c.db.close()
    reopened = LocalControlStore(str(tmp_path / "control.db"))
    version, state = reopened.current()
    assert version == 4
    assert state["models"][MODEL]["enabled"] and state["projects"]["caliber"]["paused"]
    assert state["budgets"]["overall"] == {"week": 250.0}
    assert len(reopened.history()) == 4


def test_unreadable_or_missing_controls_fail_closed(tmp_path):
    blocked = ControlGate(FailClosed("required"), REPOS)
    assert "unavailable" in blocked.execution_block()
    with pytest.raises(ControlBlocked):
        blocked.check_request(None, "openrouter", "vendor-a/model-1", None, 1.0, None, None, 0)
    g = gate_from_env({"LEDGERSLAB_CONTROL_REQUIRED": "true"})
    assert g is not None and g.execution_block() is not None
    assert gate_from_env({}) is None  # not configured and not required: legacy behaviour
    bad = gate_from_env({"LEDGERSLAB_CONTROL_ISSUE": "5", "LEDGERSLAB_CONTROL_KEY": "short"})
    assert bad.execution_block() is not None


# ----------------------------------------------------------- kill switches ---

def test_master_stop_blocks_dispatch_and_resume_restarts(tmp_path):
    c = control(tmp_path, {"master_stop": True})
    store = Store()
    store.upsert_task("synthetic/lab#1")
    m = run(Dispatcher(store, team(3), control=gate(c)).run())
    assert m.dispatched == 0 and store.task("synthetic/lab#1").stage == READY
    c.update({"master_stop": False, "confirm": "RESUME"}, "admin", "resume", None)
    m = run(Dispatcher(store, team(3), control=gate(c)).run())
    assert m.completed == 3


def test_project_and_agent_pauses_are_enforced_by_the_dispatcher(tmp_path):
    c = control(tmp_path, {"project": "caliber", "paused": True}, {"agent": "peer-1", "paused": True})
    store = Store()
    store.upsert_task("issue#7")          # legacy Caliber key
    store.upsert_task("synthetic/lab#2")  # Ledger's Lab
    run(Dispatcher(store, team(3), control=gate(c)).run())
    assert store.task("issue#7").stage == READY and store.task("issue#7").attempts == 0
    assert store.task("synthetic/lab#2").stage != READY
    claimers = {e["actor"] for e in store.audit_log() if e["action"] == "claim"}
    assert "peer-1" not in claimers


def test_switch_during_running_work_releases_lease_without_consuming_retries(tmp_path):
    c = control(tmp_path, enabled())
    store = Store()
    store.upsert_task("synthetic/lab#3")
    b = budget(store, c)

    async def worker(job):
        # The administrator hits the master switch while this stage runs.
        c.update({"master_stop": True}, "admin", "incident", None)
        await asyncio.to_thread(b.reserve, "openrouter", "vendor-a/model-1", "x" * 30, 0,
                                job.key)
        return Result(PASS, sha="never")
    m = run(Dispatcher(store, [Peer("p1", "v1", worker)], control=gate(c)).run())
    task = store.task("synthetic/lab#3")
    assert task.stage == READY and task.attempts == 0 and not task.needs_human
    assert m.control_releases == 1 and m.errors == 0
    assert [e["action"] for e in store.audit_log("synthetic/lab#3")][-1] == "released_by_control"
    assert c.cancellations(open_only=True) == []  # acknowledged by the runtime
    assert store.db.execute("SELECT COUNT(*) FROM spend").fetchone()[0] == 0


def test_all_llm_switch_and_disabled_or_unassigned_models_are_refused(tmp_path):
    c = control(tmp_path, enabled(functions=["build"]),
                {"model": "openrouter/vendor-b/model-2", "enabled": False})
    store = Store()
    b = budget(store, c)
    b.reserve("openrouter", "vendor-a/model-1", "ok", 0, "synthetic/lab#1")
    with pytest.raises(ControlBlocked, match="disabled"):
        b.reserve("openrouter", "vendor-b/model-2", "ok", 0, "synthetic/lab#1")
    with pytest.raises(ControlBlocked, match="not registered"):
        b.reserve("openrouter", "vendor-c/model-3", "ok", 0, "synthetic/lab#1")
    run_id = store.db.execute(
        "INSERT INTO worker_runs (task,agent_id,function,provider,vendor,model,started_at,"
        "heartbeat_at) VALUES ('synthetic/lab#1','agt-1','review:2','openrouter','vendor-a',"
        "'vendor-a/model-1',0,0)").lastrowid
    token = WORKER_RUN_ID.set(run_id)
    try:
        with pytest.raises(ControlBlocked, match="not assigned to verify"):
            b.reserve("openrouter", "vendor-a/model-1", "ok", 0, "synthetic/lab#1")
    finally:
        WORKER_RUN_ID.reset(token)
    c.update({"llm_stop": True}, "admin", "stop inference", None)
    with pytest.raises(ControlBlocked, match="all LLM"):
        b.reserve("openrouter", "vendor-a/model-1", "ok", 0, "synthetic/lab#1")
    assert issubclass(ControlBlocked, BudgetRefused)


# ----------------------------------------------------------------- budgets ---

def test_concurrent_reservations_cannot_exceed_a_budget(tmp_path):
    c = control(tmp_path, enabled(), {"budget": "overall", "windows": {"week": 10}})
    store = Store(str(tmp_path / "ledger.db"))
    results = []

    def attempt():
        b = budget(store, c)
        try:
            b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#9")  # ~$32 est.
        except ControlBlocked:
            results.append("refused")
        else:
            results.append("ok")
    # Each request is estimated at the token floor; shrink the price so ~3 fit.
    PRICES[("openrouter", "vendor-a/model-1")] = (100_000.0, 0.0)  # $0.1 per token -> $3.2
    try:
        threads = [threading.Thread(target=attempt) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        PRICES[("openrouter", "vendor-a/model-1")] = (1_000_000.0, 0.0)
    reserved = store.db.execute("SELECT SUM(reserved_usd) FROM spend").fetchone()[0]
    assert results.count("ok") == 3 and reserved <= 10
    assert c.alerts()  # thresholds crossed are recorded once per period


def test_scoped_budgets_and_request_and_task_limits(tmp_path):
    c = control(tmp_path, enabled(), {"budget": "project:caliber", "windows": {"day": 40}},
                {"limits": {"per_request_usd": 50, "per_task_usd": 70}})
    store = Store()
    b = budget(store, c)
    b.reserve("openrouter", "vendor-a/model-1", "", 0, "issue#7")          # $32
    with pytest.raises(ControlBlocked, match="project:caliber day"):
        b.reserve("openrouter", "vendor-a/model-1", "", 0, "issue#7")
    b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#1")  # other project
    with pytest.raises(ControlBlocked, match="per-task"):
        b.reserve("openrouter", "vendor-a/model-1", "x" * 30, 0, "synthetic/lab#1")
    with pytest.raises(ControlBlocked, match="per-request"):
        b.reserve("openrouter", "vendor-a/model-1", "x" * 90, 0, "synthetic/lab#2")


def test_unpriced_model_cannot_bypass_budgets(tmp_path):
    c = control(tmp_path, enabled("openrouter/vendor-z/unpriced"),
                {"budget": "overall", "windows": {"month": 100}})
    with pytest.raises(ControlBlocked, match="no price"):
        budget(Store(), c).reserve("openrouter", "vendor-z/unpriced", "", 0, None)


def test_calendar_windows():
    ts = 1_765_400_000  # 2025-12-10T20:53:20Z, a Wednesday
    assert window_start("hour", ts) == 1_765_400_000 - 3200
    assert window_start("week", ts) == 1_765_152_000  # Monday 2025-12-08
    assert window_start("month", ts) == 1_764_547_200  # 2025-12-01


# ------------------------------------------------------ hosted runner source ---

class Comments:
    def __init__(self, items, locked=True, pages=None):
        self.items, self.locked, self.pages = items, locked, pages
        self.calls = 0

    def get(self, path):
        assert path.startswith("/repos/synthetic/lab/issues/5")
        self.calls += 1
        if path == "/repos/synthetic/lab/issues/5":
            return {"number": 5, "locked": self.locked}
        if self.pages is not None:
            return self.pages(path)
        return self.items if "page=1" in path and "page=1" == path.rsplit("&", 1)[-1] else []


def comment(state, version, key, user=1, at="2026-12-10T10:00:00Z", cid=1, issued=None):
    from runtime.control import utc_timestamp
    return {"id": cid, "user": {"id": user}, "created_at": at,
            "body": control_comment(state, version, key, "change",
                                    issued if issued is not None else utc_timestamp(at))}


def test_github_source_trusts_only_signed_records_from_administrators():
    from runtime.control import default_state
    key = b"k" * 32
    stopped = dict(default_state(), master_stop=True)
    open_state = default_state()
    good = comment(stopped, 7, key, at="2026-12-10T10:00:00Z", cid=1)
    forged = comment(open_state, 8, key, user=99, at="2026-12-10T11:00:00Z", cid=2)
    bad_sig = comment(open_state, 9, b"x" * 32, at="2026-12-10T12:00:00Z", cid=3)
    src = GitHubControlSource(Comments([good, forged, bad_sig]), "synthetic/lab", 5, {1}, key)
    assert src.current() == (7, stopped)
    assert ControlGate(src, REPOS).execution_block() == "master kill switch is on"
    with pytest.raises(ControlUnavailable):
        GitHubControlSource(Comments([forged]), "synthetic/lab", 5, {1}, key).current()


def test_github_source_fails_closed_when_it_cannot_refresh():
    from runtime.control import default_state
    key, now = b"k" * 32, [0.0]
    reader = Comments([comment(default_state(), 1, key)])
    src = GitHubControlSource(reader, "synthetic/lab", 5, {1}, key, ttl=10, max_age=60,
                              clock=lambda: now[0])
    assert src.current()[0] == 1

    def down(path):
        raise OSError("network")
    reader.get = down
    now[0] = 30
    assert src.current()[0] == 1          # within max_age: last verified state
    now[0] = 200
    with pytest.raises(ControlUnavailable):
        src.current()


# --------------------------------------------------------------- dashboard ---

@contextmanager
def server(centre):
    tower = Tower("missing.db", {"Ledger’s Lab": "synthetic/lab"}, None)
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tower, {"localhost"}, centre)) as srv:
        thread = threading.Thread(target=srv.serve_forever)
        thread.start()
        try:
            yield srv.server_port
        finally:
            srv.shutdown()
            thread.join()


def request(port, method, path, body=None, headers=None):
    with closing(HTTPConnection("localhost", port, timeout=5)) as client:
        payload = json.dumps(body).encode() if body is not None else None
        client.request(method, path, body=payload, headers=headers or {})
        r = client.getresponse()
        return r.status, json.loads(r.read() or b"null")


ADMIN = {"X-Admin-Token": TOKEN, "X-Requested-With": "ledgerslab-admin",
         "Content-Type": "application/json"}


def test_dashboard_requires_administrator_for_every_control(tmp_path):
    c = control(tmp_path)
    centre = ControlCentre(c, None, AdminAuth(DIGEST), REPOS)
    change = {"change": {"master_stop": True}, "reason": "test", "expected_version": 1}
    with server(centre) as port:
        assert request(port, "GET", "/api/control")[0] == 401
        assert request(port, "GET", "/api/control", headers={"X-Admin-Token": "wrong"})[0] == 401
        assert request(port, "POST", "/api/control/change", change,
                       {**ADMIN, "X-Admin-Token": "wrong"})[0] == 401
        no_csrf = {k: v for k, v in ADMIN.items() if k != "X-Requested-With"}
        assert request(port, "POST", "/api/control/change", change, no_csrf)[0] == 403
        assert request(port, "POST", "/api/control/change", change,
                       {**ADMIN, "Sec-Fetch-Site": "cross-site"})[0] == 403
        assert request(port, "POST", "/api/control/change", change,
                       {**ADMIN, "Host": "evil.example"})[0] == 403
        assert c.current()[1]["master_stop"] is False
        status, out = request(port, "POST", "/api/control/change", change, ADMIN)
        assert status == 200 and out["version"] == 2
        assert request(port, "POST", "/api/control/change", change, ADMIN)[0] == 409  # stale
        resume = {"change": {"master_stop": False}, "reason": "ok", "expected_version": 2}
        assert request(port, "POST", "/api/control/change", resume, ADMIN)[0] == 400
        status, view = request(port, "GET", "/api/control", headers={"X-Admin-Token": TOKEN})
        assert status == 200 and view["status"]["level"] == "critical"
        assert view["ledger"]["status"] == "unavailable" and view["ledger"]["windows"] is None
        assert TOKEN not in json.dumps(view) and DIGEST not in json.dumps(view)
        for _ in range(10):
            request(port, "GET", "/api/control", headers={"X-Admin-Token": "guess"})
        assert request(port, "GET", "/api/control", headers={"X-Admin-Token": TOKEN})[0] == 429


def test_controls_are_disabled_without_a_configured_admin_token(tmp_path):
    centre = ControlCentre(control(tmp_path), None, AdminAuth(None), REPOS)
    with server(centre) as port:
        assert request(port, "GET", "/api/control", headers={"X-Admin-Token": "x"})[0] == 503
        with closing(HTTPConnection("localhost", port, timeout=5)) as client:
            client.request("GET", "/admin")
            page = client.getresponse()
            assert page.status == 200 and b"Master kill switch" in page.read()
            assert "script-src 'self'" in page.headers["Content-Security-Policy"]


def test_failed_publication_to_hosted_runners_is_reported(tmp_path):
    class Down:
        def publish(self, *a):
            raise OSError("offline")
    centre = ControlCentre(control(tmp_path), None, AdminAuth(DIGEST), REPOS, publisher=Down())
    out = centre.change({"llm_stop": True}, "stop", None)
    assert out["publication"]["status"] == "failed" and out["publication"]["version"] == 2


def test_spend_summary_separates_actual_estimated_and_reserved(tmp_path):
    c = control(tmp_path, enabled(), {"budget": "overall", "windows": {"week": 200}})
    ledger = Store(str(tmp_path / "ledger.db"))
    b = budget(ledger, c)
    r1 = b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#1")
    b.settle(r1, 10, 0)                     # actual: $10
    r2 = b.reserve("openrouter", "vendor-a/model-1", "", 0, "issue#7")
    b.settle(r2, None, None)                # usage unreported: estimated at reservation
    b.reserve("openrouter", "vendor-a/model-1", "", 0, "issue#7")  # still in flight
    centre = ControlCentre(c, str(tmp_path / "ledger.db"), AdminAuth(DIGEST), REPOS)
    week = centre.view()["ledger"]["windows"]["week"]
    assert week["actual_usd"] == 10 and week["estimated_usd"] == 32 and week["reserved_usd"] == 32
    assert week["committed_usd"] == 74
    budgets = centre.view()["ledger"]["budgets"]
    assert budgets[0]["remaining_usd"] == 126
    projects = {p["project"]: p["committed_usd"] for p in centre.view()["ledger"]["projects"]}
    assert projects == {"caliber": 64, "ledgerslab": 10}


def test_in_flight_reservations_count_towards_agent_and_function_budgets(tmp_path):
    c = control(tmp_path, enabled(), {"budget": "agent:agt-1", "windows": {"day": 70}},
                {"budget": "function:improve", "windows": {"day": 40}})
    store = Store()
    b = budget(store, c)

    def run_for(agent, function):
        return store.db.execute(
            "INSERT INTO worker_runs (task,agent_id,function,provider,vendor,model,started_at,"
            "heartbeat_at) VALUES ('synthetic/lab#4',?,?,'openrouter','vendor-a',"
            "'vendor-a/model-1',0,0)", (agent, function)).lastrowid

    token = WORKER_RUN_ID.set(run_for("agt-1", "ready"))
    try:
        b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#4")  # $32, unsettled
        b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#4")  # $64
        with pytest.raises(ControlBlocked, match="agent:agt-1 day"):
            b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#4")
    finally:
        WORKER_RUN_ID.reset(token)
    token = WORKER_RUN_ID.set(run_for("agt-2", "review:1"))
    try:
        b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#4")
        with pytest.raises(ControlBlocked, match="function:improve day"):
            b.reserve("openrouter", "vendor-a/model-1", "", 0, "synthetic/lab#4")
    finally:
        WORKER_RUN_ID.reset(token)


def test_github_source_requires_a_locked_issue_and_reads_every_page():
    from runtime.control import default_state
    key = b"k" * 32
    record = comment(default_state(), 1, key)
    with pytest.raises(ControlUnavailable, match="locked"):
        GitHubControlSource(Comments([record], locked=False), "synthetic/lab", 5, {1}, key).current()
    # Spam fills every page: a newer stop could be hidden, so fail closed.
    spam = [{"id": i, "user": {"id": 99}, "created_at": "2026-12-10T09:00:00Z", "body": "x"}
            for i in range(100)]
    flooded = Comments([], pages=lambda path: [record] + spam[1:] if path.endswith("page=1")
                       else spam)
    with pytest.raises(ControlUnavailable, match="too many comments"):
        GitHubControlSource(flooded, "synthetic/lab", 5, {1}, key).current()


def test_github_source_follows_pages_and_prefers_newest_record_after_store_rebuild():
    from runtime.control import default_state
    key = b"k" * 32
    old_open = comment(default_state(), 42, key, at="2026-12-10T09:00:00Z", cid=1)
    filler = [{"id": 10 + i, "user": {"id": 99}, "created_at": "2026-12-10T09:30:00Z",
               "body": "noise"} for i in range(99)]
    # The dashboard store was rebuilt: version numbers restarted at 2.
    new_stop = comment(dict(default_state(), master_stop=True), 2, key,
                       at="2026-12-10T10:00:00Z", cid=500)
    pages = {"page=1": [old_open] + filler, "page=2": [new_stop]}
    src = GitHubControlSource(Comments([], pages=lambda path: pages.get(path.rsplit("&", 1)[-1], [])),
                              "synthetic/lab", 5, {1}, key)
    assert src.current() == (2, dict(default_state(), master_stop=True))


def test_workflow_expressions_are_well_formed():
    import re
    from pathlib import Path
    for wf in (Path(__file__).parents[1] / ".github/workflows").glob("*.yml"):
        text = wf.read_text()
        bad = re.search(r"\$\{\s*(?:vars|secrets|github|inputs|steps|env|needs|matrix|runner)\.",
                        text)
        assert not bad, f"{wf.name}: single-brace GitHub expression"
        for name in ("LEDGERSLAB_CONTROL_ISSUE", "LEDGERSLAB_CONTROL_KEY"):
            for line in text.splitlines():
                if line.strip().startswith(name + ":"):
                    assert "${{" in line and "}}" in line, f"{wf.name}: {line.strip()}"


def test_unset_workflow_variables_leave_runs_ungated_but_malformed_ones_fail_closed():
    # Unset repository variables arrive as empty strings.
    empty = {"LEDGERSLAB_CONTROL_ISSUE": "", "LEDGERSLAB_CONTROL_TRUSTED_IDS": "",
             "LEDGERSLAB_CONTROL_REQUIRED": "", "LEDGERSLAB_CONTROL_KEY": "", "GITHUB_TOKEN": "t"}
    assert gate_from_env(empty) is None
    literal = dict(empty, LEDGERSLAB_CONTROL_ISSUE="${ vars.LEDGERSLAB_CONTROL_ISSUE }")
    assert gate_from_env(literal).execution_block() is not None


def test_failed_publication_is_retried_until_confirmed(tmp_path):
    now = [1000.0]

    class Flaky:
        def __init__(self):
            self.calls = []

        def publish(self, state, version, reason):
            self.calls.append(version)
            if len(self.calls) == 1:
                raise OSError("offline")
    pub = Flaky()
    centre = ControlCentre(control(tmp_path, {"llm_stop": True}), None, AdminAuth(DIGEST), REPOS,
                           publisher=pub, clock=lambda: now[0])
    # Initial publish at start-up failed.
    assert centre.publication["status"] == "failed"
    centre.view()
    assert centre.publication["status"] == "failed" and pub.calls == [2]  # within 30 s
    now[0] += 31
    view = centre.view()
    assert view["publication"] == {"status": "confirmed", "version": 2, "at": now[0], "error": None}
    centre.view()
    assert pub.calls == [2, 2]  # confirmed: no further republication


def test_fresh_store_is_never_published_over_the_runners_controls(tmp_path):
    calls = []

    class Pub:
        def publish(self, state, version, reason):
            calls.append(version)
    ControlCentre(control(tmp_path), None, AdminAuth(DIGEST), REPOS, publisher=Pub())
    assert calls == []


def test_restore_adopts_a_verified_state_as_the_next_version(tmp_path):
    store = control(tmp_path)
    assert store.restore({"master_stop": True}, "restore", "from issue") == 2
    version, state = store.current()
    assert version == 2 and state["master_stop"] is True
    with pytest.raises(Exception):
        store.restore({"nonsense": 1}, "restore", "bad")


def test_request_level_refusal_does_not_hang_the_dispatcher(tmp_path):
    c = control(tmp_path, enabled(), {"llm_stop": True})
    store = Store()
    store.upsert_task("synthetic/lab#5")
    b = budget(store, c)

    async def worker(job):
        await asyncio.to_thread(b.reserve, "openrouter", "vendor-a/model-1", "x", 0, job.key)
        return Result(PASS, sha="never")

    async def bounded():
        return await asyncio.wait_for(
            Dispatcher(store, [Peer("p1", "v1", worker)], control=gate(c)).run(), 5)
    m = run(bounded())  # previously waited forever
    task = store.task("synthetic/lab#5")
    assert m.control_releases == 1 and task.stage == READY and task.attempts == 0


def test_read_only_reviews_are_attributed_and_honour_function_controls(tmp_path):
    from runtime.peers import review_worker
    from runtime.providers import OpenRouterProvider
    c = control(tmp_path, enabled(functions=["build"]))
    store = Store()
    calls = []

    def transport(method, url, headers, body, timeout):
        calls.append(url)
        return 200, json.dumps({"choices": [{"message": {"content": '{"verdict": "pass"}'}}],
                                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()
    provider = OpenRouterProvider("vendor-a/model-1", budget(store, c), api_key="k" * 20,
                                  transport=transport)
    store.upsert_task("synthetic/lab#6", stage=REVIEW1, head_sha="a" * 40)
    worker = review_worker(provider, lambda key: "+change\n")
    m = run(Dispatcher(store, [Peer("reviewer-1", "vendor-a", worker)], control=gate(c)).run())
    assert calls == [] and m.control_releases == 1  # model assigned only to build
    c.update({"model": MODEL, "functions": ["build", "improve"]}, "admin", "allow review", None)
    c.update({"budget": "function:improve", "windows": {"day": 0}}, "admin", "zero budget", None)
    run(Dispatcher(store, [Peer("reviewer-2", "vendor-a", worker)], control=gate(c)).run())
    assert calls == []  # zero improve budget is enforced for reviews too


def test_legacy_pr_keys_belong_to_caliber(tmp_path):
    from runtime.control import project_of
    assert project_of("pr#1", REPOS) == "caliber" and project_of("issue#2", REPOS) == "caliber"
    c = control(tmp_path, enabled(), {"project": "caliber", "paused": True})
    with pytest.raises(ControlBlocked, match="caliber is paused"):
        budget(Store(), c).reserve("openrouter", "vendor-a/model-1", "x", 0, "pr#1")
    assert gate(c).task_blocked("pr#1")


def test_persistent_dispatcher_resumes_after_an_execution_pause_clears(tmp_path):
    c = control(tmp_path, {"master_stop": True})
    store = Store()
    store.upsert_task("synthetic/lab#7")

    async def scenario():
        disp = Dispatcher(store, team(3), idle_exit=False, control=gate(c))
        disp.control_recheck = 0.05
        runner = asyncio.create_task(disp.run())
        await asyncio.sleep(0.2)
        assert disp.metrics.dispatched == 0
        c.update({"master_stop": False, "confirm": "RESUME"}, "admin", "resume", None)
        for _ in range(100):  # no wake() call: the recheck must pick it up
            await asyncio.sleep(0.02)
            if disp.metrics.completed == 3:
                break
        disp.close()
        await asyncio.wait_for(runner, 5)
        return disp.metrics
    assert run(scenario()).completed == 3


def test_model_refusal_does_not_stop_other_authorised_peers(tmp_path):
    c = control(tmp_path, enabled(), {"model": "openrouter/vendor-b/model-2", "enabled": False})
    store = Store()
    store.upsert_task("synthetic/lab#8")
    b = budget(store, c)
    ran = []

    def worker(model):
        async def run_job(job):
            ran.append(model)
            await asyncio.to_thread(b.reserve, "openrouter", model, "x", 0, job.key)
            return Result(PASS, sha="b" * 40)
        return run_job
    peers = [Peer("p-disabled", "vendor-b", worker("vendor-b/model-2")),
             Peer("p-enabled", "vendor-a", worker("vendor-a/model-1"))]
    run(Dispatcher(store, peers, concurrency=1, control=gate(c)).run())
    assert "vendor-a/model-1" in ran
    assert store.task("synthetic/lab#8").stage != READY
    # Task-wide refusals still hold the task for every peer.
    c.update({"llm_stop": True}, "admin", "stop", None)
    store = Store()
    store.upsert_task("synthetic/lab#9")
    b = budget(store, c)
    ran.clear()
    m = run(Dispatcher(store, peers, control=gate(c)).run())
    assert len(ran) == 1 and m.control_releases == 1
    assert store.task("synthetic/lab#9").stage == READY


def test_expired_holds_are_dropped_even_when_the_task_moved_on(tmp_path):
    clock = [100.0]
    store = Store(clock=lambda: clock[0])
    disp = Dispatcher(store, team(1), control=gate(control(tmp_path)))
    disp._held[("synthetic/lab#10", "peer-1")] = 130.0
    assert disp._next_recheck() == 130.0
    clock[0] = 131.0  # the task has since moved to awaiting:ci; nothing else clears it
    assert disp._next_recheck() is None and disp._held == {}


def test_replayed_old_record_cannot_lift_a_newer_stop():
    from runtime.control import default_state
    key = b"k" * 32
    running = comment(default_state(), 3, key, at="2026-12-10T10:00:00Z", cid=1)
    stop = comment(dict(default_state(), master_stop=True), 4, key,
                   at="2026-12-10T11:00:00Z", cid=2)
    replay = {**running, "id": 3, "created_at": "2026-12-10T12:00:00Z"}  # same signed body
    src = GitHubControlSource(Comments([running, stop, replay]), "synthetic/lab", 5, {1}, key)
    assert src.current() == (4, dict(default_state(), master_stop=True))
    # A tampered issue time breaks the signature, so it is ignored.
    tampered = dict(running, id=4, body=running["body"].replace('"issued_at": ', '"issued_at": 9'))
    src = GitHubControlSource(Comments([stop, tampered]), "synthetic/lab", 5, {1}, key)
    assert src.current()[0] == 4
