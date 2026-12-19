"""Connect GitHub and "Quadrahelm suggests starting with" (boards approved 18 Dec 2026:
ConnectGitHub and Connected). Synthetic accounts and repositories only.

Touches no rule book rule (RULEBOOK.md covers Caliber's ledger actions); the
controls kept here are Ledger's Lab's own: only repositories the customer
shared on GitHub, the operator alone connects or starts, a person merges.
"""
import json

import pytest

from runtime.quadrahelm_missions import CHANGED, SUGGEST_MAX, MissionsError
from runtime.tenancy import TenantError
from tests.test_quadrahelm import FakeApp, make_missions, server  # noqa: F401  (fixture)
from tests.test_projects_and_start import ready_submit

NOW = 1_800_000_000.0


class DetailApp(FakeApp):
    def __init__(self):
        super().__init__()
        self.fail, self.reads = False, 0

    def installation_repositories(self, inst):
        self.reads += 1
        if self.fail:
            raise OSError("GitHub is down")
        return [{"full_name": "acme/app", "language": "Python", "pushed_at": "2027-01-15T08:00:00Z",
                 "default_branch": "main", "private": True},
                {"full_name": "acme/site", "language": None}]


def preview(client, registry, iid, repository, text, state_root, max_tasks):
    return {"repository": repository, "writes_allowed": True, "clarifications": [],
            "governance_gaps": [], "tasks": [
                {"id": "t1", "kind": "improve", "ref": 12, "phase": "clear_backlog",
                 "depends_on": [], "reason": "labelled review", "title": "Tidy the checkout"},
                {"id": "t2", "kind": "build", "ref": 14, "phase": "build_next",
                 "depends_on": ["t1"], "reason": "ready issue", "title": "Export to CSV"}][:max_tasks]}


def connected(tmp_path, app=None):
    m, registry, events = make_missions(tmp_path)
    if app is not None:
        m.app = app
        from runtime.tenancy import CredentialBroker
        m._broker = CredentialBroker(app, registry)
    m._submit, m._preview = ready_submit, preview
    m.sync("op")
    return m, registry, events


def test_repositories_lists_only_what_the_customer_shared_with_details(tmp_path):
    app = DetailApp()
    m, _, events = connected(tmp_path, app)
    r = m.repositories()
    [inst] = r["installations"]
    assert inst["manage_url"] == "https://github.com/organizations/acme/settings/installations/7"
    assert [x["repository"] for x in inst["repositories"]] == ["acme/app", "acme/site"]
    row = inst["repositories"][0]
    assert row["language"] == "Python" and row["default_branch"] == "main" and row["connected"] is False
    assert inst["repositories"][1]["language"] is None     # GitHub gave none: none shown
    reads = app.reads
    m.repositories()
    assert app.reads == reads                              # cached for a minute
    assert "acme" not in json.dumps(events.after(0))       # the shared stream: no names


def test_repositories_show_names_only_when_github_cannot_be_read(tmp_path):
    app = DetailApp()
    m, _, _ = connected(tmp_path, app)
    app.fail = True
    [inst] = m.repositories()["installations"]
    assert inst["details"] == "unavailable"
    assert inst["repositories"][0]["language"] is None     # unknown, not made up


def test_connect_switches_on_with_branch_and_test_command_then_disconnects(tmp_path):
    m, _, events = connected(tmp_path)
    out = m.connect([{"installation": 7, "repository": "acme/app", "connect": True,
                      "base_branch": "develop", "test_command": "npm test"}], "op")
    assert out == {"added": 1, "removed": 0, "connected": 1}
    [p] = m.projects()
    assert p["settings"]["enabled"] and p["settings"]["base_branch"] == "develop"
    assert p["settings"]["test_command"] == "npm test" and not p["settings"]["paused"]
    # Connected but no budget yet: it can't start, and says why.
    assert p["start_blocked"] == "Set this project's weekly budget first."
    again = m.connect([{"installation": 7, "repository": "acme/app", "connect": True,
                        "base_branch": "develop"}], "op")
    assert again["added"] == 0                              # already connected
    off = m.connect([{"installation": 7, "repository": "acme/app", "connect": False}], "op")
    assert off == {"added": 0, "removed": 1, "connected": 0}
    assert m.projects()[0]["settings"]["enabled"] is False
    assert "acme" not in json.dumps(events.after(0))


def test_connect_refuses_unshared_repositories_and_bad_settings_saving_nothing(tmp_path):
    m, _, _ = connected(tmp_path)
    with pytest.raises(TenantError):
        m.connect([{"installation": 7, "repository": "acme/other", "connect": True}], "op")
    with pytest.raises(MissionsError) as e:
        m.connect([{"installation": 7, "repository": "acme/app", "connect": True,
                    "base_branch": "staging"}], "op")      # agents never target staging
    assert e.value.status == 400 and "acme/app" in str(e.value)
    with pytest.raises(MissionsError):
        m.connect([{"installation": 7, "repository": "acme/app", "connect": True,
                    "test_command": "a\nb"}], "op")
    for bad in (None, [], "acme/app", [1]):
        with pytest.raises(MissionsError):
            m.connect(bad, "op")
    assert m.projects()[0]["settings"]["enabled"] is False  # nothing was saved


def test_connecting_again_does_not_unpause_a_paused_project(tmp_path):
    m, _, _ = connected(tmp_path)
    m.set_project(7, "acme/app", {"enabled": True, "paused": True}, "op")
    m.connect([{"installation": 7, "repository": "acme/app", "connect": True}], "op")
    assert m.projects()[0]["settings"]["paused"] is True


def test_suggestions_are_read_now_and_never_stored(tmp_path):
    m, _, _ = connected(tmp_path)
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 10}, "op")
    s = m.suggestions(None, "acme/app")
    assert [(t["kind"], t["ref"], t["max_usd"]) for t in s["tasks"]] == [("improve", 12, 5.0), ("build", 14, 15.0)]
    assert s["tasks"][0]["title"] == "Tidy the checkout" and s["weekly_usd"] == 10.0
    assert s["start_blocked"] is None and s["runner"] is False
    assert m.status()["missions"] == []                    # a suggestion is not a mission
    with pytest.raises(TenantError):
        m.suggestions(7, "acme/other")


def test_start_suggested_checks_readiness_before_planning(tmp_path):
    m, _, _ = connected(tmp_path)
    picks = [{"kind": "improve", "ref": 12}]
    with pytest.raises(MissionsError) as e:
        m.start_suggested(None, "acme/app", picks, "op")   # not switched on
    assert e.value.status == 409
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 10}, "op")
    with pytest.raises(MissionsError) as e:
        m.start_suggested(None, "acme/app", picks, "op")   # no runner on this host
    assert e.value.status == 503
    assert m.status()["missions"] == []                    # nothing planned on a refusal
    for bad in (None, [], [{"kind": "build", "ref": n} for n in range(SUGGEST_MAX + 1)]):
        with pytest.raises(MissionsError):
            m.start_suggested(None, "acme/app", bad, "op")


def test_start_suggested_starts_exactly_the_ticked_tasks(tmp_path):
    m, _, _ = connected(tmp_path)
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 10}, "op")
    m.executor = object()
    seen = {}
    m.start = lambda inst, mid, ids, actor: seen.update(inst=inst, mid=mid, ids=ids) or {"state": "active"}
    assert m.start_suggested(None, "acme/app", [{"kind": "build", "ref": 14}], "op") == {"state": "active"}
    assert seen["inst"] == 7 and seen["ids"] == ["t2"]


def test_start_suggested_refuses_when_the_repository_changed(tmp_path):
    m, _, _ = connected(tmp_path)
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 10}, "op")
    m.executor = object()
    with pytest.raises(MissionsError) as e:
        m.start_suggested(None, "acme/app", [{"kind": "build", "ref": 99}], "op")
    assert e.value.status == 409 and str(e.value) == CHANGED
    assert [x["state"] for x in m.status()["missions"]] == ["stopped"]   # no stray planned mission


def test_connect_routes_are_operator_only(server):
    from tests.test_quadrahelm import _call
    base, cookie = server
    for path in ("/api/quadrahelm/github/repositories", "/api/quadrahelm/projects/suggestions?repository=acme/app"):
        assert _call(base, path)[0] == 401
        assert _call(base, path, headers=cookie)[0] == 404   # missions off in the fixture
    anon = {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    for path in ("/api/quadrahelm/projects/connect", "/api/quadrahelm/projects/start-suggested"):
        assert _call(base, path, method="POST", body=b"{}", headers=anon)[0] == 401


@pytest.fixture
def live(tmp_path):
    """The real Tower and Quadrahelm over HTTP with missions attached (fake GitHub App)."""
    import hashlib
    import threading
    from http.server import ThreadingHTTPServer

    from runtime.control import LocalControlStore
    from runtime.control_centre import AdminAuth, ControlCentre
    from runtime.hosting import SessionAuth
    from runtime.quadrahelm_voice import Voice
    from runtime.store import Store
    from runtime.tower import make_handler
    from tests.test_quadrahelm import HOST, PASSWORD, Writer, make_quadrahelm

    state = str(tmp_path / "dash.db")
    Store(state).db.close()
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), state,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()), {})
    session = SessionAuth()
    hosting = {"session": session, "auth": centre.auth, "secure": False, "importer": None,
               "ingest_secret": b""}
    j, _ = make_quadrahelm(tmp_path, writer=Writer(), centre=centre)
    m, _, _ = connected(tmp_path, DetailApp())
    j.missions = m
    j.poll()
    handler = make_handler(j.tower, {"127.0.0.1", HOST}, centre, hosting, j,
                           Voice(lambda *a: (500, b""), env={}))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", {"Cookie": "ll_session=" + session.issue()}, m
    httpd.shutdown()
    httpd.server_close()


def test_connect_end_to_end_over_http(live):
    from tests.test_quadrahelm import _call
    base, cookie, m = live
    post = {**cookie, "Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    status, raw = _call(base, "/api/quadrahelm/github/repositories", headers=cookie)
    assert status == 200
    repos = json.loads(raw)["installations"][0]["repositories"]
    assert [r["repository"] for r in repos] == ["acme/app", "acme/site"]
    body = json.dumps({"repositories": [
        {"installation": 7, "repository": "acme/app", "connect": True, "base_branch": "main"},
        {"installation": 7, "repository": "acme/site", "connect": False}]}).encode()
    status, raw = _call(base, "/api/quadrahelm/projects/connect", "POST", body, post)
    assert status == 200 and json.loads(raw) == {"added": 1, "removed": 0, "connected": 1}
    bad = json.dumps({"repositories": [{"installation": 7, "repository": "acme/nope", "connect": True}]}).encode()
    assert _call(base, "/api/quadrahelm/projects/connect", "POST", bad, post)[0] == 403
    status, raw = _call(base, "/api/quadrahelm/projects/suggestions?installation=7&repository=acme/app",
                        headers=cookie)
    s = json.loads(raw)
    assert status == 200 and len(s["tasks"]) == 2
    assert s["start_blocked"] == "Set this project's weekly budget first."
    start = json.dumps({"installation": 7, "repository": "acme/app",
                        "tasks": [{"kind": "build", "ref": 14}]}).encode()
    status, raw = _call(base, "/api/quadrahelm/projects/start-suggested", "POST", start, post)
    assert status == 409 and "budget" in json.loads(raw)["error"]   # nothing starts without one
    [p] = json.loads(_call(base, "/api/quadrahelm/projects", headers=cookie)[1])["projects"][:1]
    assert p["settings"]["enabled"] and p["tasks"] == 0


def test_reconnecting_a_removed_project_never_unpauses_it(tmp_path):
    m, _, _ = connected(tmp_path)
    m.set_project(7, "acme/app", {"enabled": True, "paused": True}, "op")
    m.connect([{"installation": 7, "repository": "acme/app", "connect": False}], "op")
    m.connect([{"installation": 7, "repository": "acme/app", "connect": True}], "op")
    s = m.projects()[0]["settings"]
    assert s["enabled"] is True and s["paused"] is True       # still paused: a person unpauses


def test_connect_keeps_fields_not_sent_and_refuses_duplicates(tmp_path):
    m, _, _ = connected(tmp_path)
    m.connect([{"installation": 7, "repository": "acme/app", "connect": True,
                "base_branch": "develop", "test_command": "make test"}], "op")
    m.connect([{"installation": 7, "repository": "acme/app", "connect": True}], "op")
    s = m.projects()[0]["settings"]
    assert s["base_branch"] == "develop" and s["test_command"] == "make test"
    with pytest.raises(MissionsError) as e:
        m.connect([{"installation": 7, "repository": "acme/app", "connect": True},
                   {"installation": 7, "repository": "ACME/app", "connect": False}], "op")
    assert e.value.status == 400 and "twice" in str(e.value)


def test_a_disconnect_the_runner_cannot_confirm_is_reported(tmp_path):
    m, _, _ = connected(tmp_path)
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 10}, "op")

    def stuck(*a, **k):
        raise MissionsError("Sending the stop to the runner failed.", 502)
    m.set_project, real = (lambda iid, repo, changes, actor: stuck() if not changes.get("enabled")
                           else real(iid, repo, changes, actor)), m.set_project
    out = m.connect([{"installation": 7, "repository": "acme/app", "connect": False}], "op")
    assert out["removed"] == 0 and out["failed"][0]["repository"] == "acme/app"
    assert "runner failed" in out["failed"][0]["error"]


def test_suggestions_are_read_at_most_once_a_minute(tmp_path):
    m, _, _ = connected(tmp_path)
    reads = []
    m._preview = lambda *a, **k: reads.append(1) or preview(*a, **k)
    m.suggestions(None, "acme/app")
    m.suggestions(None, "acme/app")
    assert len(reads) == 1
