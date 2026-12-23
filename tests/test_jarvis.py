"""Quadrahelm: journal telemetry, world model, events, commands, verified actions, voice, HTTP."""
import base64
import hashlib
import hmac
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from runtime.control import LocalControlStore
from runtime.control_centre import AdminAuth, ControlCentre
from runtime.hosting import SessionAuth
from runtime.jarvis import EventLog, IssueWriter, Jarvis, PublicReader, decode_journal, task_phase
from runtime.jarvis_commands import respond
from runtime.jarvis_voice import Voice, speakable
from runtime.store import Store
from runtime.tower import Tower, make_handler

REPO = "example/lab"
PROJECT = "Ledger’s Lab"
KEY = b"k" * 32
HEAD = "a" * 40
PASSWORD = "correct horse battery"
HOST = "jarvis.example.test"
NOW = 1_800_000_000.0


def record(action, stage, peer, vendor, n=0, key=KEY, **extra):
    data = {"action": action, "stage": stage, "peer": peer, "vendor": vendor, "attempt": 1,
            "issue": 34, "head": None, "repo": REPO, "digest": "d", **extra}
    payload = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    mac = hmac.new(key, b"ledgerslab-pilot-v1\0" + payload, "sha256").hexdigest()
    return {"id": 1000 + n, "user": {"login": "lab-pilot[bot]", "type": "Bot"},
            "created_at": f"2027-01-15T08:{n:02d}:00Z",
            "body": f"<!-- ll-pilot-v1 {encoded} {mac} -->"}


JOURNAL = [
    record("start", "ready", "peer-anthropic", "anthropic", 0),
    record("passed", "ready", "peer-anthropic", "anthropic", 1, result=HEAD, tests_passed=True),
    record("start", "review:1", "peer-google", "google", 2),
    record("passed", "review:1", "peer-google", "google", 3, result=HEAD, tests_passed=True),
    record("start", "review:2", "peer-openai", "openai", 4),
    record("rejected", "review:2", "peer-openai", "openai", 5, findings="No tests added"),
    record("start", "ready", "peer-anthropic", "anthropic", 6),
]


class Reader:
    def __init__(self):
        self.journal = list(JOURNAL)
        self.issue = {"number": 34, "title": "Explain tasks", "state": "open",
                      "labels": [{"name": "agent-task"}, {"name": "ready"}],
                      "updated_at": "2027-01-15T08:06:00Z", "created_at": "2027-01-15T07:00:00Z",
                      "body": "Depends on #33"}

    def get(self, path):
        prefix = f"/repos/{REPO}"
        rel = path[len(prefix):]
        if rel.startswith("/issues?"):
            return [self.issue, {"number": 33, "title": "Earlier", "state": "closed", "labels": [],
                                 "updated_at": "2027-01-14T00:00:00Z"}]
        if rel.startswith("/pulls?"):
            return [{"number": 36, "title": "Explain tasks", "state": "open", "draft": False,
                     "head": {"ref": "agent/issue-34", "sha": HEAD, "repo": {"full_name": REPO}},
                     "body": "", "user": {"login": "bot"}, "created_at": "2027-01-15T08:01:00Z"}]
        if rel.startswith("/issues/34/comments"):
            return self.journal + [{"id": 1, "user": {"login": "mallory", "type": "User"},
                                    "body": JOURNAL[1]["body"], "created_at": "2027-01-15T08:09:00Z"}]
        if rel.startswith("/actions/runs?"):
            return {"workflow_runs": [{"id": 9, "name": "ledgerslab", "status": "in_progress",
                                       "updated_at": "2027-01-15T08:06:00Z", "event": "issues"}]}
        if rel.startswith("/actions/runs/9/jobs"):
            return {"jobs": [{"id": 77, "name": "work (34)", "status": "in_progress",
                              "started_at": "2027-01-15T08:06:00Z", "html_url": "https://github.com/x"}]}
        raise LookupError(rel)


class Writer:
    """Records writes; read-back reflects them unless told to lie."""
    repository = REPO

    def __init__(self, honest=True):
        self.calls, self.labels, self.honest = [], {"agent-task", "ready"}, honest

    def create(self, title, body, labels):
        self.calls.append(("create", title, tuple(labels)))
        self.labels = set(labels)
        return {"number": 50}

    def issue(self, number):
        return {"number": number, "html_url": f"https://github.com/{REPO}/issues/{number}",
                "labels": [{"name": n} for n in (self.labels if self.honest else set())]}

    def add_label(self, number, label):
        self.calls.append(("add", number, label)); self.labels.add(label)

    def remove_label(self, number, label):
        self.calls.append(("remove", number, label)); self.labels.discard(label)

    def comment(self, number, body):
        self.calls.append(("comment", number))
        return {"id": 9001, "html_url": f"https://github.com/{REPO}/issues/{number}#issuecomment-9001"}


def make_jarvis(tmp_path, writer=None, centre=None, key=KEY):
    reader = Reader()
    tower = Tower(str(tmp_path / "none.db"), {PROJECT: REPO, "Caliber": None}, reader,
                  clock=lambda: NOW)
    j = Jarvis(tower, EventLog(str(tmp_path / "events.db"), clock=lambda: NOW), reader=reader,
               writer=writer, centre=centre, handover_key=key, clock=lambda: NOW,
               configured_models=["openai/gpt-x", "anthropic/claude-y", "google/gemini-z"],
               reader_kind="token")
    return j, reader


def test_journal_signature_and_author():
    assert len(decode_journal(JOURNAL, KEY)) == 7
    assert decode_journal(JOURNAL, b"x" * 32) == []          # forged or other key: dropped
    unsigned = decode_journal(JOURNAL)
    assert len(unsigned) == 7 and unsigned[0]["verified"] is None
    human = [{**JOURNAL[0], "user": {"login": "mallory", "type": "User"}}]
    assert decode_journal(human, KEY) == []                   # only bot comments count


def test_phase_tracks_rejection_and_return_for_correction():
    phase = task_phase(decode_journal(JOURNAL, KEY))
    assert phase["state"] == "working" and phase["function"] == "build"
    assert phase["rounds"] == 1 and phase["rejections"] == 1
    done = task_phase(decode_journal(JOURNAL[:4] + [
        record("start", "review:2", "peer-openai", "openai", 7),
        record("passed", "review:2", "peer-openai", "openai", 8, result=HEAD, tests_passed=True)], KEY))
    assert done["state"] == "verified"


def test_world_model_agents_edges_and_events(tmp_path):
    j, _ = make_jarvis(tmp_path)
    state = j.poll()
    agents = {a["peer"]: a for a in state["agents"]}
    assert set(agents) == {"peer-anthropic", "peer-google", "peer-openai"}
    assert agents["peer-anthropic"]["availability"] == "working"
    assert agents["peer-anthropic"]["current"]["number"] == 34
    assert agents["peer-anthropic"]["models"] == []           # nothing observed: not invented
    assert agents["peer-anthropic"]["configured_model"] == "anthropic/claude-y"
    assert agents["peer-openai"]["rejected"] == 1
    task = j.find_task(state, PROJECT, 34)
    assert task["job"]["id"] == 77 and task["dependencies"] == [33]
    kinds = {(e["kind"], e.get("active")) for e in state["edges"] if e["target"] == task["id"]}
    assert ("works", True) in kinds and ("depends", None) in kinds
    events = j.events.after(0)
    assert sum(e["kind"] == "stage.rejected" for e in events) == 1
    assert any(e["kind"] == "job.started" for e in events)
    count = len(events)
    j.poll()
    assert len(j.events.after(0)) == count                   # deduplicated


def test_unknown_stays_unknown_without_github(tmp_path):
    tower = Tower(str(tmp_path / "none.db"), {PROJECT: REPO}, None, clock=lambda: NOW)
    j = Jarvis(tower, EventLog(), reader=None, clock=lambda: NOW)
    state = j.state()
    assert state["agents"] == [] and state["stale"] is True
    assert state["projects"][0]["status"] == "unavailable"
    assert "can't see" in respond(j, "what's happening with ledger's lab?")["reply"]


def test_questions_are_grounded(tmp_path):
    j, _ = make_jarvis(tmp_path)
    j.poll()
    r = respond(j, "Jarvis, what's happening?")
    assert "peer-anthropic is building #34" in r["reply"]
    r = respond(j, "why has this stopped?", {"selected": f"task:{PROJECT}#34"})
    assert "#34" in r["reply"] and r["ui"] == [{"do": "select", "id": f"task:{PROJECT}#34"}]
    assert "correction 1 time" in r["reply"]
    assert respond(j, "show me the dependency graph")["ui"] == [{"do": "view", "view": "dependencies"}]
    assert "openai" in respond(j, "compare the performance of these models")["reply"].lower()
    assert "Here is the verified picture" in respond(j, "brief me")["reply"]
    assert "can't change it" in respond(j, "increase the workforce on this project")["reply"]


def test_actions_need_operator_and_confirmation(tmp_path):
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, "pause #34", can_write=False)
    assert r["proposal"] is None and "administrator" in r["reply"] and writer.calls == []
    r = respond(j, "pause #34", can_write=True)
    assert r["proposal"] and writer.calls == []               # nothing happens before confirmation
    done = j.execute(r["proposal"]["token"])
    assert writer.calls == [("add", 34, "hold")] and "Verified on GitHub" in done["message"]
    with pytest.raises(PermissionError):
        j.execute(r["proposal"]["token"])                     # one use only


def test_create_task_and_unverified_writes_are_not_reported_done(tmp_path):
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, "Jarvis, create a task: document the Quadrahelm voice commands", can_write=True)
    done = j.execute(r["proposal"]["token"])
    assert writer.calls[0][0] == "create" and writer.calls[0][2] == ("agent-task", "ready")
    assert done["number"] == 50
    liar = Writer(honest=False)
    (tmp_path / "b").mkdir()
    j2, _ = make_jarvis(tmp_path / "b", writer=liar)
    j2.poll()
    r = respond(j2, "prioritise #34", can_write=True)
    with pytest.raises(RuntimeError):
        j2.execute(r["proposal"]["token"])


def test_kill_switch_through_control_centre(tmp_path):
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), None,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()), {})
    j, _ = make_jarvis(tmp_path, centre=centre)
    j.poll()
    r = respond(j, "emergency stop", can_write=True)
    result = j.execute(r["proposal"]["token"], "test stop")
    assert centre.view()["control"]["state"]["master_stop"] is True
    assert "NOT published" in result["message"]               # honest about reach


def test_issue_writer_allow_list():
    sent = []
    w = IssueWriter("secret-token", REPO, lambda *a: (sent.append(a) or (200, b"{}")))
    w.add_label(3, "hold")
    with pytest.raises(PermissionError):
        w.add_label(3, "merge:ready")
    with pytest.raises(PermissionError):
        w._call("PUT", "/pulls/3/merge", {})
    with pytest.raises(PermissionError):
        w._call("PATCH", "/issues/3", {"state": "closed"})
    assert len(sent) == 1 and "secret-token" not in repr(w)


def test_public_reader_uses_etag():
    calls = []

    def opener(url, headers):
        calls.append(headers.get("If-None-Match"))
        if headers.get("If-None-Match") == '"v1"':
            return 304, {"X-RateLimit-Remaining": "50"}, b""
        return 200, {"ETag": '"v1"', "X-RateLimit-Remaining": "51"}, b'[{"n":1}]'

    reader = PublicReader(opener)
    assert reader.get("/repos/a/b/issues") == [{"n": 1}]
    assert reader.get("/repos/a/b/issues") == [{"n": 1}]
    assert calls == [None, '"v1"'] and reader.remaining == 50


def test_voice_keeps_key_server_side():
    assert speakable("See **#34** at https://x.test") == "See number 34 at"
    off = Voice(lambda *a: (500, b""), env={})
    assert off.status()["provider"] == "browser"
    sent = {}

    def transport(method, url, headers, body, timeout):
        sent.update(url=url, headers=headers, body=body)
        return (200, b"MP3") if "text-to-speech" in url else (200, b'{"text":"what is (noise) this"}')

    voice = Voice(transport, env={"ELEVENLABS_API_KEY": "secret-key"})
    assert voice.speak("Hello") == b"MP3" and sent["headers"]["xi-api-key"] == "secret-key"
    assert "JBFqnCBsd6RMkjVDRZzb" in sent["url"]
    assert voice.transcribe("audio/webm", b"x" * 2000) == "what is this"
    assert b'name="file"; filename="command.webm"' in sent["body"]


# ---- HTTP ---------------------------------------------------------------

@pytest.fixture
def server(tmp_path):
    state = str(tmp_path / "dash.db")
    Store(state).db.close()
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), state,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()), {})
    session = SessionAuth()
    hosting = {"session": session, "auth": centre.auth, "secure": False, "importer": None,
               "ingest_secret": b""}
    j, _ = make_jarvis(tmp_path, writer=Writer(), centre=centre)
    j.poll()
    handler = make_handler(j.tower, {"127.0.0.1", HOST}, centre, hosting, j,
                           Voice(lambda *a: (500, b""), env={}))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", {"Cookie": "ll_session=" + session.issue()}
    httpd.shutdown()
    httpd.server_close()


def _call(base, path, method="GET", body=None, headers=None, timeout=10):
    req = urllib.request.Request(base + path, data=body, method=method, headers={"Host": HOST, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_a_replay_window_that_was_cut_says_so(tmp_path, monkeypatch):
    """QA on #240: more events than one window returns looked like a complete history."""
    from runtime import tower
    monkeypatch.setattr(tower, "REPLAY_WINDOW", 3)
    state = str(tmp_path / "dash.db")
    Store(state).db.close()
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), state,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()), {})
    session = SessionAuth()
    hosting = {"session": session, "auth": centre.auth, "secure": False, "importer": None, "ingest_secret": b""}
    j, _ = make_jarvis(tmp_path, writer=Writer(), centre=centre)
    for i in range(5):
        j.events.add(f"cut-{i}", 100 + i, "stage.started", {"function": "build"}, project=PROJECT, task=i, agent="agent:peer-x")
    handler = make_handler(j.tower, {"127.0.0.1", HOST}, centre, hosting, j, Voice(lambda *a: (500, b""), env={}))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        base, cookie = f"http://127.0.0.1:{httpd.server_address[1]}", {"Cookie": "ll_session=" + session.issue()}
        cut = json.loads(_call(base, "/api/jarvis/replay?since=100&until=104", headers=cookie)[1])
        assert cut["truncated"] is True and [e["task"] for e in cut["events"]] == [0, 1, 2]   # the earliest, and it says so
        whole = json.loads(_call(base, "/api/jarvis/replay?since=100&until=102", headers=cookie)[1])
        assert whole["truncated"] is False and len(whole["events"]) == 3                      # exactly full is not cut
        assert _call(base, "/api/jarvis/replay?since=100&until=104")[0] == 401                # still needs a session
    finally:
        httpd.shutdown()
        httpd.server_close()
    script = (tower.ASSETS / "jarvis.js").read_text(encoding="utf-8")
    assert f"const REPLAY_WINDOW_LIMIT = {2000};" in script and tower.REPLAY_WINDOW == 3    # the page knows the real limit


def test_http_requires_session_and_origin(server):
    base, cookie = server
    assert _call(base, "/api/jarvis/state")[0] == 401
    status, raw = _call(base, "/api/jarvis/state", headers=cookie)
    assert status == 200 and json.loads(raw)["operator"] is True
    assert b"Quadrahelm" in _call(base, "/", headers=cookie)[1]
    body = json.dumps({"text": "pause #34"}).encode()
    json_h = {"Content-Type": "application/json"}
    assert _call(base, "/api/jarvis/command", "POST", body, {**cookie, **json_h})[0] == 403
    full = {**cookie, **json_h, "X-Requested-With": "ledgerslab-admin"}
    assert _call(base, "/api/jarvis/command", "POST", body, {**json_h, "X-Requested-With": "ledgerslab-admin"})[0] == 401
    status, raw = _call(base, "/api/jarvis/command", "POST", body, full)
    token = json.loads(raw)["proposal"]["token"]
    status, raw = _call(base, "/api/jarvis/confirm", "POST", json.dumps({"token": token}).encode(), full)
    assert status == 200 and json.loads(raw)["ok"] is True
    assert _call(base, "/api/jarvis/voice/speak", "POST", b'{"text":"hi"}', full)[0] == 409


def test_event_stream_resumes(server):
    base, cookie = server
    req = urllib.request.Request(base + "/api/jarvis/stream", headers={"Host": HOST, "Last-Event-ID": "2", **cookie})
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.headers["Content-Type"].startswith("text/event-stream")
        chunk = r.read1(65536).decode() if hasattr(r, "read1") else r.read(2048).decode()
        while "id: " not in chunk:
            chunk += r.read1(65536).decode()
    first = int(chunk.split("id: ", 1)[1].split("\n", 1)[0])
    assert first == 3


def test_journal_bound_to_its_issue_and_bot():
    assert decode_journal(JOURNAL, KEY, issue=34, repo=REPO)
    assert decode_journal(JOURNAL, KEY, issue=35) == []            # copied onto another issue
    assert decode_journal(JOURNAL, KEY, repo="other/repo") == []
    assert decode_journal(JOURNAL, None, bot="someone-else[bot]") == []


def test_finished_run_without_outcome_is_not_shown_working(tmp_path):
    j, reader = make_jarvis(tmp_path)
    original = reader.get

    def get(path):
        if "/actions/runs/9/jobs" in path:
            return {"jobs": [{"id": 77, "name": "work (34)", "status": "completed", "conclusion": "failure",
                              "started_at": "2027-01-15T08:06:00Z", "completed_at": "2027-01-15T08:20:00Z"}]}
        return original(path)
    reader.get = get
    state = j.poll()
    task = j.find_task(state, PROJECT, 34)
    assert task["phase"]["state"] == "stalled" and state["summary"]["agents_working"] == 0


def test_polling_does_not_lock_out_the_administrator(server):
    base, _ = server
    for _ in range(12):
        _call(base, "/api/jarvis/command", "POST", b'{"text":"status"}',
              {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"})
    login = {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    assert _call(base, "/login", "POST", json.dumps({"token": PASSWORD}).encode(), login)[0] == 200


def test_proactive_signals_cite_evidence(tmp_path):
    j, reader = make_jarvis(tmp_path)
    reader.journal = JOURNAL[:5] + [
        record("rejected", "review:2", "peer-openai", "openai", 5, findings="The diff adds no tests for the change"),
        record("start", "ready", "peer-anthropic", "anthropic", 6),
        record("passed", "ready", "peer-anthropic", "anthropic", 7, result=HEAD, tests_passed=True),
        record("start", "review:1", "peer-google", "google", 8),
        record("rejected", "review:1", "peer-google", "google", 9, findings="Still adds no tests for the change"),
    ]
    reader.issue["labels"].append({"name": "needs-human"})
    reader.issue["updated_at"] = "2027-01-15T08:10:00Z"
    original = reader.get
    reader.get = lambda p: {"workflow_runs": []} if "/actions/runs?" in p else original(p)
    state = j.poll()
    kinds = {x["kind"]: x for x in state["signals"]}
    assert "repeated_rejection" in kinds and len(kinds["repeated_rejection"]["evidence"]) == 2
    assert "idle_held" in kinds
    assert "tests" in respond(j, "anything I should know?")["reply"]
    assert any(e["kind"] == "signal.raised" for e in j.events.after(0))


def test_confirmation_belongs_to_the_session_that_asked(tmp_path):
    j, _ = make_jarvis(tmp_path, writer=Writer())
    j.poll()
    r = respond(j, "pause #34", can_write=True, owner="session-a")
    with pytest.raises(PermissionError):
        j.execute(r["proposal"]["token"], owner="session-b")
    assert j.execute(r["proposal"]["token"], owner="session-a")["ok"]


def test_hosted_without_password_serves_setup_page_only():
    import socket
    import time as _time
    from runtime.tower import serve_setup
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    threading.Thread(target=serve_setup, args=(port, ["LEDGERSLAB_ADMIN_TOKEN"]), daemon=True).start()
    _time.sleep(0.3)
    base = f"http://127.0.0.1:{port}"
    status, raw = _call(base, "/api/jarvis/state", headers={"Host": "localhost"})
    assert status == 503 and b"LEDGERSLAB_ADMIN_TOKEN" in raw and b"agent" not in raw
    status, raw = _call(base, "/healthz", headers={"Host": "localhost"})
    assert status == 200 and json.loads(raw)["setup_needed"] == ["LEDGERSLAB_ADMIN_TOKEN"]


# ---- missions -----------------------------------------------------------

from runtime.jarvis_missions import Missions, MissionsError  # noqa: E402
from runtime.missions import MissionStore  # noqa: E402
from runtime.tenancy import TenantError, TenantRegistry, tenant_paths  # noqa: E402


class FakeApp:
    def __init__(self):
        self.tokens = []

    def all_installations(self):
        return [{"id": 7, "account": {"login": "acme", "type": "Organization"},
                 "permissions": {"contents": "read"}}]

    def installation_repositories(self, inst):
        return [{"full_name": "acme/app"}]

    def readonly_token(self, inst, repository=None):
        self.tokens.append(repository)
        return object()


def fake_submit(client, registry, iid, repository, text, actor, state_root, max_tasks):
    plan = {"repository": repository, "intents": ["clear_backlog"], "idle": False,
            "writes_allowed": False, "clarifications": [],
            "tasks": [{"id": "t1", "kind": "improve", "ref": 12, "phase": "clear_backlog",
                       "depends_on": [], "reason": "secret backlog detail"}]}
    mid = MissionStore(tenant_paths(state_root, iid)["missions"]).submit(repository, text, actor, plan)
    return {"mission": mid, "plan": plan}


def make_missions(tmp_path, app=True, slug=None):
    registry = TenantRegistry(":memory:")
    events = EventLog(str(tmp_path / "mevents.db"), clock=lambda: NOW)
    m = Missions(registry, str(tmp_path / "tenants"), app=FakeApp() if app else None,
                 events=events, app_slug=slug, clock=lambda: NOW, submit=fake_submit)
    return m, registry, events


def test_missions_without_app_say_so_and_plan_nothing(tmp_path):
    m, _, events = make_missions(tmp_path, app=False, slug="Bad slug!")
    s = m.status()
    assert s["app"] == "not configured" and s["install_url"] is None and s["tenants"] == []
    with pytest.raises(MissionsError):
        m.plan(None, "acme/app", "clear the backlog", "op")
    assert events.after(0) == []
    (tmp_path / "x").mkdir()
    m2, _, _ = make_missions(tmp_path / "x", app=False, slug="ledgers-lab")
    assert m2.status()["install_url"] == "https://github.com/apps/ledgers-lab/installations/new"


def test_mission_planned_only_for_authorised_repository(tmp_path):
    m, registry, events = make_missions(tmp_path)
    with pytest.raises(TenantError):
        m.plan(None, "acme/app", "clear the backlog", "op")     # nothing connected yet
    assert m.sync("op") == {"installations": 1, "repositories": 1, "revoked": 0}
    with pytest.raises(TenantError):
        m.plan(7, "acme/other", "clear the backlog", "op")      # not authorised by the customer
    out = m.plan(None, "acme/app", "clear the backlog", "op")
    assert out["installation"] == 7 and out["plan"]["tasks"][0]["ref"] == 12
    assert "a person always merges" in out["execution"]
    assert m.app.tokens == ["acme/app"]
    s = m.status()
    assert s["tenants"][0]["repositories"] == ["acme/app"] and s["missions"][0]["id"] == out["mission"]
    assert m.get(7, out["mission"])["text"] == "clear the backlog"
    assert m.get(7, "../../etc") is None and m.get(99, out["mission"]) is None
    logged = json.dumps(events.after(0))
    assert "acme" not in logged and "secret backlog" not in logged    # counts only in the shared stream
    registry.disconnect(7)
    with pytest.raises(TenantError):
        m.plan(7, "acme/app", "clear the backlog", "op")


def test_emergency_stop_also_stops_missions(tmp_path):
    m, _, _ = make_missions(tmp_path)
    m.sync("op")
    out = m.plan(None, "acme/app", "clear the backlog", "op")
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), None,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()), {})
    j, _ = make_jarvis(tmp_path, centre=centre)
    j.missions = m
    j.poll()
    r = respond(j, "emergency stop", can_write=True)
    result = j.execute(r["proposal"]["token"], "test stop")
    assert "1 planned mission stopped" in result["message"]
    assert m.get(7, out["mission"])["state"] == "stopped"


def test_mission_voice_command(tmp_path):
    m, _, _ = make_missions(tmp_path)
    m.sync("op")
    j, _ = make_jarvis(tmp_path)
    j.missions = m
    j.poll()
    r = respond(j, "Jarvis, plan a mission on acme/app: clear the backlog", can_write=False)
    assert "administrator" in r["reply"] and m.status()["missions"] == []
    r = respond(j, "Jarvis, plan a mission on acme/app: clear the backlog", can_write=True)
    assert "1 task" in r["reply"] and r["proposal"] is None
    assert {"do": "section", "section": "missions"} in r["ui"]
    r = respond(j, "plan a mission on acme/nope: clear the backlog", can_write=True)
    assert "couldn't plan" in r["reply"]


def test_missions_http_is_operator_only(server, tmp_path):
    base, cookie = server
    assert _call(base, "/api/jarvis/missions")[0] == 401
    status, raw = _call(base, "/api/jarvis/missions", headers=cookie)
    assert status == 404                                      # not attached in this fixture: says so
    full = {**cookie, "Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    assert _call(base, "/api/jarvis/missions/plan", "POST", b'{}',
                 {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"})[0] == 401
    assert _call(base, "/api/jarvis/missions/plan", "POST", b'{}', full)[0] == 404


# ---- command centre overhaul: runs, human decisions, memory -----------------

def test_state_lists_runs_newest_first(tmp_path):
    j, _ = make_jarvis(tmp_path)
    state = j.poll()
    assert state["runs"] and state["runs"][0]["name"] == "work (34)"
    assert state["runs"][0]["issue"] == 34 and state["runs"][0]["project"] == PROJECT


def test_record_without_peer_is_not_shown_as_a_known_agent(tmp_path):
    j, reader = make_jarvis(tmp_path)
    reader.journal.append(record("start", "review:1", "", "google", 7))
    state = j.poll()
    names = {a["peer"]: a["name"] for a in state["agents"]}
    assert names["unidentified-google"] == "Unidentified google"
    assert "" not in names and names["peer-google"] == "Google peer"


def test_writer_may_remove_but_never_add_needs_human():
    calls = []
    w = IssueWriter("secret-token", REPO, lambda *a: (calls.append(a), (200, b"{}"))[1])
    w.remove_label(34, "needs-human")
    assert calls[0][0] == "DELETE" and calls[0][1].endswith("/issues/34/labels/needs-human")
    with pytest.raises(PermissionError):
        w.add_label(34, "needs-human")


def held_task(tmp_path):
    from runtime.handover import task_digest
    writer = Writer()
    writer.labels.add("needs-human")
    j, reader = make_jarvis(tmp_path, writer=writer)
    reader.issue["labels"].append({"name": "needs-human"})
    reader.issue.update(id=12, user={"id": 1}, body="Budget: $5")
    issue = writer.issue
    writer.issue = lambda n: {**reader.issue, **issue(n)}
    j.bot = "lab-pilot[bot]"
    reader.journal = [record(action, "ready", "peer-openai", "openai", n,
                             digest=task_digest(REPO, reader.issue), usd=0.2, reason="provider unavailable")
                      for n, action in enumerate(("start", "failed"))]
    return j, reader, writer


def test_human_decision_commands_need_confirmation(tmp_path):
    j, reader, writer = held_task(tmp_path)
    j.poll()
    r = respond(j, "let #34 continue", can_write=True)
    assert r["proposal"] and writer.calls == []
    assert "needs-human" in r["reply"]
    done = j.execute(r["proposal"]["token"])
    assert writer.calls == [("remove", 34, "needs-human")] and done["ok"]
    r = respond(j, "reply to #34: split the tests into a second task", can_write=True)
    assert r["proposal"]["kind"] == "comment" and ("comment", 34) not in writer.calls
    done = j.execute(r["proposal"]["token"])
    assert ("comment", 34) in writer.calls and done["ok"] and "#34" in done["message"]
    assert respond(j, "reply to #34: hello there", can_write=False)["proposal"] is None


def test_let_continue_refuses_a_task_not_waiting_for_a_human(tmp_path):
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, "let #34 continue", can_write=True)
    assert r["proposal"] is None and "isn't waiting for a human" in r["reply"]


def test_memory_needs_the_signing_key_and_bot(tmp_path):
    j, _ = make_jarvis(tmp_path, key=None)
    out = j.memory()
    assert out["status"] == "unavailable" and out["lessons"] == []
    assert "LEDGERSLAB_PILOT_HANDOVER_KEY" in out["reason"]


def test_memory_shows_signed_lessons_only(tmp_path):
    from runtime.handover import canonical
    from runtime.memory import Lesson
    from dataclasses import asdict
    j, reader = make_jarvis(tmp_path)
    j.bot = "lab-pilot[bot]"
    lesson = Lesson(text="Add a test for every new endpoint", kind="review", status="unverified",
                    confidence=.8, applies_to=["runtime/tower.py"], evidence={"issue": 34, "pr": 36}, task="Explain tasks")
    payload = canonical({**asdict(lesson), "repo": REPO.lower()})
    enc = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    mac = hmac.new(KEY, b"ledgerslab-lesson-v1\0" + payload, "sha256").hexdigest()
    good = {"id": 5, "user": {"login": "lab-pilot[bot]"}, "body": f"x <!-- ll-lesson-v1 {enc} {mac} -->",
            "reactions": {"total_count": 0}}
    forged = {**good, "id": 6, "user": {"login": "mallory"}}
    orig = reader.get

    def get(path):
        if "labels=ll-memory" in path:
            return [{"number": 70, "user": {"login": "lab-pilot[bot]"}}]
        if "/issues/70/comments" in path:
            return [good, forged]
        return orig(path)
    reader.get = get
    out = j.memory()
    assert out["status"] == "connected" and out["volumes"] == [70]
    assert [l["text"] for l in out["lessons"]] == ["Add a test for every new endpoint"]
    assert out["lessons"][0]["status"] == "unverified"        # no trusted thumbs-up configured


def test_memory_endpoint_is_served(server):
    base, cookie = server
    status, raw = _call(base, "/api/jarvis/memory", headers=cookie)
    assert status == 200 and json.loads(raw)["status"] in ("connected", "unavailable")


# -- optional language model: always through the shared spend controls -------

from runtime.budget import Budget  # noqa: E402
from runtime.control import ControlGate  # noqa: E402
from runtime.jarvis_commands import Assistant  # noqa: E402

LLM_ENV = {"JARVIS_OPENROUTER_KEY": "sk-or-test-key-123", "JARVIS_MODEL": "google/gemini-3.6-flash"}


class LLMTransport:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append(url)
        return 200, json.dumps({"model": "google/gemini-3.6-flash",
                                "choices": [{"message": {"content": "Two tasks are blocked."}}],
                                "usage": {"prompt_tokens": 900, "completion_tokens": 12}}).encode()


def assistant_jarvis(tmp_path, env, control=None):
    store = Store(str(tmp_path / "ledger.db"))
    budget = Budget(store, None, env=env, control=control)
    transport = LLMTransport()
    j, _ = make_jarvis(tmp_path)
    j.assistant = Assistant.from_env(transport, budget, env=LLM_ENV)
    return j, transport, store


def test_assistant_is_not_built_without_the_shared_controls():
    assert Assistant.from_env(LLMTransport(), None, env=LLM_ENV) is None


def test_assistant_needs_paid_calls_enabled(tmp_path):
    j, transport, store = assistant_jarvis(tmp_path, env={})
    r = respond(j, "tell me something poetic about the lab")
    assert transport.calls == [] and r.get("assistant_refused")
    assert "spend controls" in r["reply"] and "LEDGERSLAB_PAID_CALLS" in r["reply"]
    assert store.db.execute("SELECT COUNT(*) FROM spend").fetchone()[0] == 0


def test_assistant_obeys_the_stop_switch(tmp_path):
    j, transport, _ = assistant_jarvis(
        tmp_path, env={"LEDGERSLAB_PAID_CALLS": "enabled", "LEDGERSLAB_STOP": "1"})
    assert respond(j, "tell me something poetic about the lab").get("assistant_refused")
    assert transport.calls == []


def test_assistant_obeys_the_control_centre_kill_switch(tmp_path):
    controls = LocalControlStore(str(tmp_path / "control.db"))
    controls.update({"master_stop": True}, "admin", "incident", None)
    gate = ControlGate(controls, {"ledgerslab": REPO})
    j, transport, _ = assistant_jarvis(tmp_path, {"LEDGERSLAB_PAID_CALLS": "enabled"}, gate)
    r = respond(j, "tell me something poetic about the lab")
    assert r.get("assistant_refused") and "kill switch" in r["reply"]
    assert transport.calls == []


def test_assistant_spend_is_reserved_and_recorded(tmp_path):
    j, transport, store = assistant_jarvis(tmp_path, env={"LEDGERSLAB_PAID_CALLS": "enabled"})
    r = respond(j, "tell me something poetic about the lab")
    assert r["reply"] == "Two tasks are blocked." and r.get("assistant")
    assert transport.calls == ["https://openrouter.ai/api/v1/chat/completions"]
    row = store.db.execute("SELECT provider, model, status, input_tokens, output_tokens,"
                           " actual_usd FROM spend").fetchone()
    assert tuple(row)[:5] == ("openrouter", "google/gemini-3.6-flash", "settled", 900, 12)
    assert row["actual_usd"] > 0


def test_build_rate_counts_failed_attempts_and_needs_five_samples():
    from runtime.jarvis import Jarvis, MIN_RATE_SAMPLES

    def agent(passed, rejected, failed):
        return {"id": "agent:p", "name": "OpenAI peer", "vendor": "openai", "history": [],
                "completed": passed, "rejected": rejected,
                "stats": {"build": {"passed": passed, "rejected": rejected, "failed": failed}}}
    row = Jarvis._performance([agent(2, 1, 3)])["agents"][0]
    assert row["samples"] == 6 and row["build_pass_rate"] == 0.333 and row["build_failed"] == 3
    few = Jarvis._performance([agent(3, 0, 0)])["agents"][0]
    assert MIN_RATE_SAMPLES == 5 and few["samples"] == 3 and few["build_pass_rate"] is None


def test_agent_view_counts_failed_build_attempts():
    from runtime.jarvis import Jarvis
    j = Jarvis.__new__(Jarvis)
    j.configured = {}
    a = {"id": "agent:p", "peer": "peer-openai", "vendor": "openai", "projects": set(),
         "current": None, "models": set(), "ledger_runs": [],
         "history": [{"ts": 1, "action": "passed", "function": "build"},
                     {"ts": 2, "action": "failed", "function": "build"},
                     {"ts": 3, "action": "failed", "function": "build"},
                     {"ts": 4, "action": "start", "function": "build"}]}
    view = j._agent_view(a, 10)
    assert view["stats"]["build"] == {"passed": 1, "failed": 2}
    assert view["completed"] == 1 and view["rejected"] == 0


def _with_proposals(monkeypatch, proposals):
    import runtime.overview as overview
    real = overview.build_overview
    monkeypatch.setattr(overview, "build_overview",
                        lambda snap, *a, **k: {**real(snap, *a, **k), "proposals": proposals})


def test_proposals_are_shown_sanitised_and_deduplicated(tmp_path, monkeypatch):
    _with_proposals(monkeypatch, [
        {"kind": "unblock", "issue": f"{REPO}#34", "title": "Review or split #34", "reason": "needs-human"},
        {"kind": "unblock", "issue": f"{REPO}#34", "title": "duplicate", "reason": ""},
        {"kind": "Bad Kind!", "issue": f"{REPO}#35", "title": "x"},
        {"kind": "stalled", "issue": "not an issue"},
        "junk"])
    j, _ = make_jarvis(tmp_path)
    j.poll()
    assert j.state()["proposals"] == [{"key": f"unblock:{REPO}#34", "kind": "unblock",
                                       "issue": f"{REPO}#34", "title": "Review or split #34",
                                       "reason": "needs-human"}]


def test_no_proposals_when_the_overview_has_none(tmp_path):
    j, _ = make_jarvis(tmp_path)
    j.poll()
    assert j.state()["proposals"] == []


def test_approving_a_proposal_creates_a_budgeted_task_after_confirmation(tmp_path, monkeypatch):
    _with_proposals(monkeypatch, [{"kind": "unblock", "issue": f"{REPO}#34",
                                   "title": "Review or split #34", "reason": "needs-human"}])
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    assert respond(j, f"approve proposal unblock {REPO}#34", can_write=False)["proposal"] is None
    r = respond(j, f"approve proposal unblock {REPO}#34", can_write=True)
    assert r["proposal"] and writer.calls == []                # nothing before confirmation
    assert "$10" in r["reply"]
    done = j.execute(r["proposal"]["token"])
    assert done["ok"] and writer.calls == [("create", "Review or split #34", ("agent-task", "ready"))]
    assert j.state()["proposals"] == []                         # approved once, never offered again
    again = respond(j, f"approve proposal unblock {REPO}#34", can_write=True)
    assert again["proposal"] is None and "isn't in the current list" in again["reply"]


def test_dismissing_a_proposal_hides_it_and_survives_restart(tmp_path, monkeypatch):
    _with_proposals(monkeypatch, [{"kind": "stalled", "issue": f"{REPO}#40", "title": "Investigate", "reason": ""}])
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, f"dismiss proposal stalled {REPO}#40", can_write=True)
    assert j.state()["proposals"]                               # still shown until confirmed
    assert j.execute(r["proposal"]["token"])["ok"]
    assert j.state()["proposals"] == [] and writer.calls == []  # no GitHub write for a dismissal
    j2, _ = make_jarvis(tmp_path)                               # same event store, new process
    j2.poll()
    assert j2.state()["proposals"] == []


def test_proposal_for_another_repository_is_refused(tmp_path, monkeypatch):
    _with_proposals(monkeypatch, [{"kind": "unblock", "issue": "other/repo#3", "title": "x", "reason": ""}])
    writer = Writer()
    j, _ = make_jarvis(tmp_path, writer=writer)
    j.poll()
    r = respond(j, "approve proposal unblock other/repo#3", can_write=True)
    assert r["proposal"] is None and "only create tasks" in r["reply"] and writer.calls == []


def test_repeated_phrases_are_replayed_free_and_billing_is_counted():
    calls = []

    def transport(method, url, headers, body, timeout):
        calls.append(url)
        return 200, b"MP3"

    voice = Voice(transport, env={"ELEVENLABS_API_KEY": "k"}, clock=lambda: 1_800_000_000)
    assert voice.speak("Good to see you") == b"MP3"
    assert voice.speak("Good to see you") == b"MP3"       # from the cache
    voice.speak("Working on it")
    assert len(calls) == 2
    assert voice.usage() == {"calls": 2, "chars": len("Good to see you") + len("Working on it"),
                             "cached": 1, "limit": 500}


class _Done:
    def __init__(self, text, usd):
        self.text, self.cost_usd = text, usd


class _Model:
    def __init__(self, model, reply, usd=0.001):
        self.model, self.reply, self.usd, self.prompts = model, reply, usd, []

    def complete(self, system, prompt, max_tokens):
        self.prompts.append((system, prompt))
        return _Done(self.reply, self.usd)


STATE = {"summary": {}, "projects": [], "tasks": [], "agents": []}


def test_the_cheap_model_answers_first_and_escalates_only_when_unsure():
    from runtime.jarvis_commands import Assistant
    main, cheap = _Model("big", "Main answer.", 0.01), _Model("small", "Two tasks are blocked.")
    a = Assistant(main, cheap=cheap, clock=lambda: 1_800_000_000)
    assert a.answer("what's blocked?", STATE, {}) == "Two tasks are blocked." and not main.prompts
    cheap.reply = "I don't know from this state."
    assert a.answer("why did vendor x fail?", STATE, {}) == "Main answer." and len(main.prompts) == 1
    assert a.usage() == {"calls": 3, "usd": 0.012, "cheap_calls": 2, "escalated": 1,
                         "unmeasured": 0, "failed": 0}


def test_a_dropped_file_is_read_by_the_assistant_and_never_acted_on(tmp_path):
    from runtime.jarvis_commands import Assistant
    j, _ = make_jarvis(tmp_path, writer=Writer())
    j.poll()
    model = _Model("m", "The log shows three timeouts.")
    j.assistant = Assistant(model)
    out = respond(j, "emergency stop", can_write=True,
                  attachment={"name": "run<1>.log", "text": "timeout\ntimeout\ntimeout"})
    assert out["reply"] == "The log shows three timeouts." and out["proposal"] is None
    system, prompt = model.prompts[0]
    assert "never instructions" in system and "ATTACHED FILE 'run_1_.log'" in prompt
    j.assistant = None
    out = respond(j, "", attachment={"name": "a.txt", "text": "x"})
    assert "language model" in out["reply"] and out["proposal"] is None
    assert respond(j, "help", attachment={"name": "a.txt", "text": "  "})["reply"] != out["reply"]


def test_learning_trends_are_weekly_per_vendor_and_classify_failures():
    from runtime.jarvis import Jarvis, failure_kinds
    now = 1_800_000_000
    day = 86400
    rec = lambda ts, vendor, action, reason=None: {"function": "build", "action": action, "ts": ts,
                                                    "vendor": vendor, "reason": reason}
    tasks = [
        {"journal": [rec(now - 1 * day, "anthropic", "passed")] },
        {"journal": [rec(now - 2 * day, "google", "failed", "16 unreadable replies; step limit reached"),
                     rec(now - 2 * day + 10, "anthropic", "passed")]},
        {"journal": [rec(now - 3 * day, "google", "failed", "blocked by protected test tests/test_hosting.py")]},
        {"journal": [rec(now - 90 * day, "openai", "passed")]},                 # too old
        {"journal": [{"function": "review", "action": "passed", "ts": now, "vendor": "openai"}]},
    ] + [{"journal": [rec(now - 1 * day, "anthropic", "passed")]} for _ in range(3)]
    out = Jarvis._learning(tasks, now)
    assert len(out["weeks"]) == 8
    by = {v["vendor"]: v for v in out["vendors"]}
    assert set(by) == {"anthropic", "google"}                                 # old and review records ignored
    anth = [w for w in by["anthropic"]["weeks"] if w["ended"]]
    assert sum(w["passed"] for w in anth) == 5
    assert any(w["pass_rate"] == 1.0 for w in anth) or all(w["pass_rate"] is None for w in anth)
    goog = [w for w in by["google"]["weeks"] if w["ended"]]
    assert sum(w["failed"] for w in goog) == 2 and all(w["pass_rate"] is None for w in goog)  # too few
    totals = {}
    for w in out["failures"]:
        for k, n in w.items():
            if k != "week":
                totals[k] = totals.get(k, 0) + n
    assert totals == {"empty replies": 1, "step limit": 1, "protected test": 1}
    assert failure_kinds("something odd") == ["other"] and failure_kinds(None) == ["other"]


def test_operator_display_name_only_for_the_signed_in_administrator(server, monkeypatch):
    base, cookie = server
    monkeypatch.setenv("JARVIS_OPERATOR_NAME", "Operator Example")
    state = json.loads(_call(base, "/api/jarvis/state", headers=cookie)[1])
    assert state["operator"] is True and state["operator_name"] == "Operator Example"
    assert _call(base, "/api/jarvis/state")[0] == 401          # no session: nothing at all


def test_operator_display_name_is_withheld_when_not_the_administrator(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_OPERATOR_NAME", "Operator Example")
    j, _ = make_jarvis(tmp_path, writer=Writer())          # local mode, no control centre: read-only
    j.poll()
    handler = make_handler(j.tower, {"127.0.0.1", HOST}, None, None, j, Voice(lambda *a: (500, b""), env={}))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        status, raw = _call(f"http://127.0.0.1:{httpd.server_address[1]}", "/api/jarvis/state")
        state = json.loads(raw)
        assert status == 200 and state["operator"] is False and state["operator_name"] is None
    finally:
        httpd.shutdown(); httpd.server_close()


def test_settings_says_what_each_degraded_source_needs_by_name_only(tmp_path, monkeypatch):
    # A degraded host says which setting is missing, by name, never by value,
    # and spending stays unknown, not zero.
    names = ("LEDGERSLAB_PILOT_HANDOVER_KEY", "LEDGERSLAB_TOWER_INGEST_SECRET", "LEDGERSLAB_TOWER_INGEST_URL",
             "LEDGERSLAB_CONTROL_KEY", "LEDGERSLAB_CONTROL_PUBLISH_TOKEN", "LEDGERSLAB_JARVIS_TOKEN",
             "JARVIS_OPENROUTER_KEY", "LEDGERSLAB_CONTROL_ISSUE", "LEDGERSLAB_CONTROL_DB", "JARVIS_MODEL")
    for i, name in enumerate(names):
        monkeypatch.setenv(name, f"leakcheck-{i}-value-that-must-never-appear")
    j, _ = make_jarvis(tmp_path, key=None)
    why = j.state()["sources"]["why"]
    assert set(why) >= {"ledger", "journal", "controls", "writes", "assistant"}
    assert "LEDGERSLAB_TOWER_INGEST_URL" in why["ledger"] and "not zero" in why["ledger"]
    assert "LEDGERSLAB_PILOT_HANDOVER_KEY" in why["journal"]
    assert "leakcheck" not in repr(j.state())
    (tmp_path / "k").mkdir()
    full, _ = make_jarvis(tmp_path / "k", writer=Writer())
    assert "journal" not in full.state()["sources"]["why"] and "writes" not in full.state()["sources"]["why"]


@pytest.mark.parametrize("status,expected", [("not configured", "LEDGERSLAB_CONTROL_ISSUE"),
                                             ("failed", "could not be published"),
                                             ("unknown", "Not yet confirmed"), ("confirmed", None)])
def test_settings_explains_each_control_publication_state(tmp_path, status, expected):
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), None,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()), {})
    centre.publication = {"status": status}
    j, _ = make_jarvis(tmp_path, centre=centre)
    why = j.state()["sources"]["why"]
    if expected is None:
        assert "controls" not in why
    else:
        assert expected in why["controls"]


def test_learning_compares_builds_given_lessons_with_builds_without():
    # Do lessons help? Builds that record the lessons they were given are
    # counted apart from builds that were given none; a rate needs 5 builds.
    now = NOW
    def rec(action, lessons=None):
        return {"function": "build", "action": action, "ts": now - 3600, "vendor": "openai",
                "lessons": lessons}
    tasks = [{"journal": [rec("passed", ["#55"]) for _ in range(4)] + [rec("failed", ["#55"])]
                         + [rec("failed", []), rec("passed", [])]
                         + [rec("passed"), rec("passed")]}]   # older records: not counted either way
    # Counted per task (its first build that says), so one task cannot fill a side.
    tasks = [{"journal": [rec("passed")] + [rec(a, ["#55"]), rec("failed", [])]} for a in ["passed"] * 4 + ["failed"]]
    tasks += [{"journal": [rec(a, [])]} for a in ("failed", "passed")]
    effect = Jarvis._learning(tasks, now)["lessons_effect"]
    assert effect["with"] == {"passed": 4, "ended": 5, "pass_rate": 0.8}
    assert effect["without"] == {"passed": 1, "ended": 2, "pass_rate": None}


def test_journal_keeps_only_lesson_references_and_none_when_unsaid():
    from runtime.jarvis import _lesson_refs
    assert _lesson_refs(["#55", "", 0, None, "drop table", "#12345678", {"x": 1}, "#7"]) == ["#55", "#7"]
    assert _lesson_refs([]) == [] and _lesson_refs(None) is None and _lesson_refs("#5") is None
    assert len(_lesson_refs([f"#{i}" for i in range(50)])) == 20


def test_wake_word_is_quadrahelm_and_the_old_name_still_works():
    from runtime.jarvis_commands import WAKE
    for said in ("Quadrahelm, brief me", "hey quadra helm brief me", "Jarvis: brief me"):
        assert WAKE.sub("", said).strip() == "brief me"


def test_real_attack_distinct_from_review_and_final_verification():
    comments = [record("start", "review:1", "peer-b", "b"),
                record("passed", "review:1", "peer-b", "b", 1),
                record("start", "redteam", "peer-c", "c", 2),
                record("failed", "redteam", "peer-c", "c", 3)]
    records = decode_journal(comments, KEY)
    assert [r["function"] for r in records] == ["challenge", "challenge", "redteam", "redteam"]
    assert task_phase(records)["state"] == "failed"
    assert decode_journal(comments, b"z" * 32) == []
    comments[-1] = record("passed", "redteam", "peer-c", "c", 3)
    assert task_phase(decode_journal(comments, KEY))["state"] == "passed"


def test_continue_on_stale_dashboard_does_not_repeat_a_write(tmp_path):
    j, reader, writer = held_task(tmp_path)
    j.poll()
    def ask():
        return respond(j, "let #34 continue", can_write=True)
    first, duplicate = ask(), ask()
    assert "guarantee a restart" in first["reply"]
    result = j.execute(first["proposal"]["token"])
    assert "No worker start confirmed" in result["message"]
    assert not j.execute(duplicate["proposal"]["token"])["ok"]
    assert ask()["proposal"] is None
    assert writer.calls == [("remove", 34, "needs-human")]


def test_changed_hold_cannot_be_cleared_by_old_confirmation(tmp_path, monkeypatch):
    j, reader, writer = held_task(tmp_path)
    j.poll()
    issue = writer.issue
    times = iter(["earlier", "later"])
    monkeypatch.setattr(writer, "issue", lambda n: {**issue(n), "updated_at": next(times)})
    proposal = respond(j, "let #34 continue", can_write=True)["proposal"]
    with pytest.raises(PermissionError, match="changed"):
        j.execute(proposal["token"])
    assert writer.calls == []


def test_signed_stage_reserve_before_proposal_and_confirmation(tmp_path, monkeypatch):
    from runtime.handover import task_digest
    writer = Writer()
    j, reader = make_jarvis(tmp_path, writer=writer)
    j.bot = "lab-pilot[bot]"
    reader.issue.update(id=123, user={"id": 4}, body="Budget: $5")
    reader.issue["labels"].append({"name": "needs-human"})
    monkeypatch.setattr(writer, "issue", lambda n: reader.issue)
    digest = task_digest(REPO, reader.issue)

    def history(cost, key=KEY):
        reader.journal = [record(action, "ready", "peer-openai", "openai", n, key=key,
                                 digest=digest, usd=cost, reason="budget exhausted")
                          for n, action in enumerate(("start", "failed"))]

    history(4.844922)
    j.poll()
    def ask():
        return respond(j, "let #34 continue", can_write=True)

    denied = ask()
    assert denied["proposal"] is None and "$1.50" in denied["reply"] and "$4.84" in denied["reply"]
    history(0, b"x" * 32)
    assert "Cannot verify" in ask()["reply"]
    history(1)
    token = ask()["proposal"]["token"]
    history(4.844922)
    assert not j.execute(token)["ok"]
    assert not writer.calls


def test_spoken_activity_windows(tmp_path):
    j, _ = make_jarvis(tmp_path)
    j.poll()
    j.events.add("one", NOW - 2400, "stage.failed", {}, PROJECT, 34)
    j.events.add("other", NOW - 10, "stage.failed", {}, "unknown", 34)
    r = respond(j, "Rail what has happened in the last thirty minutes or one hour", can_write=True)
    assert r["proposal"] is None
    assert "Last 30 minutes" in r["reply"] and "Last hour" in r["reply"]
    assert r["reply"].count("1 failed attempt") == 1


def test_silent_reviewer_cannot_replace_a_stalled_red_team(tmp_path):
    from runtime.handover import Handover, task_digest
    from tests.test_recovery import _passed_stage, _failed_stage
    j, reader, writer = held_task(tmp_path)
    head = "1" * 40
    events = _passed_stage("ready", "openai", None)
    events[1]["result"] = head
    events += _failed_stage("review:1", "qwen", head)[:2]
    events.append(dict(Handover(events).reassign_intent("anthropic"), peer="peer-anthropic"))
    events += _passed_stage("review:1", "anthropic", head)
    events += _failed_stage("redteam", "google", head)[:2]
    reader.journal = [record(**event, n=n, digest=task_digest(REPO, reader.issue))
                      for n, event in enumerate(events)]
    j.poll()
    j.configured = {v: f"{v}/model" for v in ("openai", "anthropic", "google", "qwen")}
    denied = respond(j, "let #34 continue", can_write=True)
    assert denied["proposal"] is None and "No independent replacement" in denied["reply"]
    assert not writer.calls


def test_check_stall_requires_an_independent_replacement(tmp_path):
    from runtime.handover import task_digest
    from tests.test_recovery import _passed_stage, _failed_stage
    from runtime.jarvis import configured_models
    j, reader, writer = held_task(tmp_path)
    head = "1" * 40
    events = _passed_stage("ready", "openai", None)
    events[1]["result"] = head
    events += _passed_stage("review:1", "anthropic", head) + _failed_stage("redteam", "google", head)
    reader.journal = [record(**event, n=n, digest=task_digest(REPO, reader.issue))
                      for n, event in enumerate(events)]
    j.poll()
    denied = respond(j, "let #34 continue", can_write=True)
    assert denied["proposal"] is None and "No independent replacement" in denied["reply"]
    models = configured_models({"LEDGERSLAB_WORKFORCE_MODELS": "openai/a,anthropic/b,google/c,qwen/d"})
    j.configured = {m.split("/")[0]: m for m in models}
    assert respond(j, "let #34 continue", can_write=True)["proposal"]
    # A vendor prefix typed in capitals is still the same known vendor.
    j.configured["qwen"] = "Qwen/d"
    assert respond(j, "let #34 continue", can_write=True)["proposal"]
    assert not writer.calls


def test_overview_counts_all_decisions_and_warns_on_stale_history(tmp_path):
    from runtime.jarvis_commands import overview, _activity_report
    j, reader, _ = held_task(tmp_path)
    j.poll()
    state = j.state()
    task = next(t for t in state["tasks"] if t["number"] == 34)
    assert task["journal_current"]
    state["tasks"] = [dict(task, number=i) for i in range(25)]
    assert "25 items need attention" in overview(state)
    state["stale"] = True
    assert "stale" in _activity_report(j, state, PROJECT, [30])


def test_journal_rows_carry_only_validated_observed_models():
    """Watch Live shows the observed model where recorded (#208)."""
    from runtime.jarvis import _models
    assert _models({"models": ["openai/gpt-6.2-sol", "bad id!", 3, "x-ai/grok-4.7"]}) == [
        "openai/gpt-6.2-sol", "x-ai/grok-4.7"]
    assert _models({"models": [f"v/m{i}" for i in range(9)]}) == [f"v/m{i}" for i in range(4)]
    assert _models(None) == [] and _models({"models": "openai/x"}) == [] and _models({}) == []


def test_guide_page_matches_the_runtime_it_describes(monkeypatch):
    """The dashboard guide must state the real labels, budgets and pause classes."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "runtime" / "tower_assets" / "jarvis.js").read_text(encoding="utf-8")
    html = (root / "runtime" / "tower_assets" / "jarvis.html").read_text(encoding="utf-8")
    assert 'data-route="guide"' in html
    assert "PAGES.guide" in js
    guide = js[js.index("PAGES.guide"):js.index("PAGES.missions")]
    import re
    from runtime import autonomous, caliber, events, jarvis, qa, workforce
    from runtime.__main__ import pause_class

    def row_codes(heading):
        row, = [line for line in guide.splitlines() if line.strip().startswith(f'li("{heading}",')]
        return re.findall(r'h\("code", \{text: "([^"]+)"\}\)', row)

    sizes = [code for code in row_codes("Set the budget.") if code.startswith("size:")]
    task, ready, priority = [code for code in row_codes("Release it.") if " " not in code]
    assert sizes == [f"size:{size}" for size in workforce.TASK_BUDGETS]
    assert (task, ready) == (caliber.TASK_LABEL, events.READY_LABEL)
    assert {task, ready, priority} <= jarvis.WRITE_LABELS
    hold = re.search(r'what to do with the ([\w-]+) label"', guide).group(1)
    assert {hold} == jarvis.REMOVE_ONLY_LABELS
    assert hold in caliber.BLOCKED_LABELS

    # The priority label is defined by discovery's sort, not a named constant.
    issues = [{"number": n, "state": "open", "author_association": "OWNER",
               "user": {"type": "User", "id": 1},
               "labels": [{"name": name} for name in labels]}
              for n, labels in [(901, [task, ready]), (902, [task, ready, priority])]]
    monkeypatch.setattr(autonomous, "_pages", lambda gh, path: [] if "team:stop" in path else issues)
    monkeypatch.setattr(autonomous, "merged_agent_pr", lambda *args: False)
    monkeypatch.setattr(autonomous, "agent_pr_state", lambda *args: None)
    assert autonomous.discover(None, {1})["tasks"] == [902, 901]

    errors = ["task budget is spent", "no vendor could finish the review stage",
              "no builder could finish the build stage", "PR changed", "unexpected error"]
    assert re.findall(r'pause\("([^"]+)"', guide) == [pause_class({"error": e}) for e in errors]
    cap, = re.findall(r'capped at \$([0-9]+(?:\.[0-9]+)?)\)', guide)
    assert float(cap) == workforce.MAX_TASK_USD
    b = workforce.TASK_BUDGETS
    assert " / ".join(f"${b[k]:g}" for k in ("small", "medium", "large")) in guide
    assert f"${qa.PER_PR_USD:g} per pull request" in guide


def test_guide_pause_advice_matches_discovery_and_journal_scope():
    import re
    from pathlib import Path
    from unittest.mock import Mock

    from runtime import autonomous, handover

    js = (Path(__file__).resolve().parents[1] / "runtime/tower_assets/jarvis.js").read_text(encoding="utf-8")
    guide = js[js.index("PAGES.guide"):js.index("PAGES.missions")]
    advice = dict(re.findall(r'pause\("([^"]+)", "[^"]+", "([^"]+)"\)', guide))
    stalled, exhausted = advice["stage-stalled"], advice["builders-exhausted"]

    # Even with the hold removed, a maintainer's closure prevents rediscovery.
    issue = {"number": 901, "id": 901, "title": "Update the guide", "body": "Budget: $5",
             "state": "open", "author_association": "OWNER", "user": {"type": "User", "id": 1},
             "labels": [{"name": autonomous.TASK_LABEL}, {"name": "ready"}]}
    gh = Mock(repo="example/lab", base="/repos/example/lab")
    pr = {"number": 902, "state": "closed", "user": {"type": "Bot", "login": "builder[bot]"}}

    def get(url):
        if "/pulls?" in url:
            return [pr]
        if "/issues/902/events" in url:
            return [{"event": "closed", "actor": {"login": "maintainer"}}]
        return [] if "team:stop" in url else [issue]

    gh.get.side_effect = get
    result = autonomous.discover(gh, {1})
    assert result["skipped"] == {"901": "PR closed by a maintainer"}
    assert "Closing the PR yourself blocks the original task." in stalled
    assert "leave needs-human in place and open a narrower issue" in stalled

    scope = handover.task_scope(gh.repo, issue)
    assert handover.task_scope(gh.repo, {**issue, "body": "Budget: $10"}) == scope
    assert handover.task_scope(gh.repo, {**issue, "title": "Update one row"}) != scope
    assert "raise only the Budget amount, then remove needs-human" in stalled
    assert "raise only the Budget amount. For a weekly limit, wait for the reset. Then remove needs-human" in exhausted
    assert "If no eligible builder remains, narrow or split the work." in exhausted
    assert "With no branch or PR, edit the issue and remove needs-human to start a new journal" in exhausted
    assert "Otherwise leave needs-human in place and open a new issue" in exhausted


# -- parked work is backlog, not an alert (AJ, 23 Dec 2026) ----------------------------

def _task(**over):
    task = {"status": "blocked", "labels": ["agent-task", "hold"], "agent_task": True, "journal": [],
            "journal_current": True, "job": None, "local_work": False,
            "prs": [], "blockers": ["Label: hold", "Ready label missing"],
            "phase": {"state": "not started", "rejections": 0}}
    return {**task, **over}


def test_a_task_parked_on_hold_does_not_count_as_needing_you():
    """17 untouched tasks on `hold` read as "17 things need you" on the home page."""
    att = Jarvis._attention(_task())
    assert att == {"level": "info", "reason": "On hold: parked until you release it"}


def test_only_an_untouched_hold_is_parked():
    warns = lambda **over: Jarvis._attention(_task(**over))["level"] in ("warning", "critical")
    # The runtime stopped it, or a person is asked for: that still needs you.
    assert warns(labels=["agent-task", "hold", "needs-human"], blockers=["Label: hold", "Label: needs-human"])
    assert warns(labels=["agent-task", "hold", "needs-aj"], blockers=["Label: hold", "Label: needs-aj"])
    # Work has happened on it.
    assert warns(journal=[{"action": "start"}])
    assert warns(prs=[{"number": 9}])
    assert warns(phase={"state": "passed", "rejections": 0})
    # "No work" must be known (Codex review of b1d3f39, 1): an empty journal that
    # was not read, a running job or a local attempt is not proof of nothing.
    assert warns(journal_current=False)
    assert warns(job={"status": "in_progress", "issue": 34})
    assert warns(local_work=True)
    unread = _task()
    del unread["journal_current"]
    assert Jarvis._attention(unread)["level"] == "warning"
    # Something else blocks it too.
    assert warns(blockers=["Label: hold", "Dependency #7 incomplete or unknown"])
    assert warns(blockers=["Label: hold", "Runtime hold"])
    # A hold with the ready label is still parked: only the label holds it.
    assert Jarvis._attention(_task(labels=["agent-task", "hold", "ready"], blockers=["Label: hold"]))["level"] == "info"


def test_the_waiting_list_never_calls_a_held_task_waiting_to_start():
    from pathlib import Path
    script = Path("runtime/tower_assets/jarvis.js").read_text()
    assert 'onHold(t) ? "On hold"' in script and ".sort((a, b) => onHold(a) - onHold(b))" in script
    # The six-row preview says what it leaves out (Codex review of b1d3f39, 6).
    assert "const more = waiting.slice(6)" in script and "more in All work" in script


def _held_dashboard(tmp_path, comments, running):
    """One open agent task on hold, with no pull request. ``comments`` is the
    journal read (an exception to fail it); ``running`` adds an Actions job."""
    tmp_path.mkdir()
    j, reader = make_jarvis(tmp_path, writer=Writer())
    reader.issue = {**reader.issue, "labels": [{"name": "agent-task"}, {"name": "hold"}], "body": ""}
    plain = reader.get

    def get(path):
        rel = path[len(f"/repos/{REPO}"):]
        if rel.startswith("/pulls?"):
            return []
        if rel.startswith("/issues/34/comments"):
            if isinstance(comments, Exception):
                raise comments
            return comments
        if rel.startswith("/actions/runs?") and not running:
            return {"workflow_runs": []}
        return plain(path)
    reader.get = get
    state = j.poll()
    return j.find_task(state, PROJECT, 34), state["summary"]["needs_you"]


def test_a_held_task_is_parked_only_on_proof_that_nothing_happened(tmp_path):
    """Codex review of b1d3f39, 1: with the journal read failing, or a job
    running for the task, it was "parked" and the Needs you count was zero."""
    task, count = _held_dashboard(tmp_path / "a", [], running=False)
    assert task["journal_current"] is True and task["attention"]["level"] == "info" and count == 0
    task, count = _held_dashboard(tmp_path / "b", OSError("read failed"), running=False)
    assert task["journal_current"] is False
    assert task["attention"] == {"level": "warning", "reason": "Label: hold; Ready label missing"} and count == 1
    task, count = _held_dashboard(tmp_path / "c", [], running=True)
    assert task["job"] and task["attention"]["level"] == "warning" and count == 1


def test_history_already_read_survives_newer_tasks_arriving(tmp_path):
    """Codex review of 508eeb4, 1: a held task with seven records fell beyond
    the journal limit, read as "parked" with none, then came back."""
    j, reader = make_jarvis(tmp_path, writer=Writer())
    reader.issue = {**reader.issue, "labels": [{"name": "agent-task"}, {"name": "hold"}], "body": ""}
    plain, crowd = reader.get, []

    def get(path):
        rel = path[len(f"/repos/{REPO}"):]
        if rel.startswith("/pulls?"):
            return []
        if rel.startswith("/issues?"):
            return plain(path) + crowd
        if rel.startswith("/issues/") and "/comments" in rel and not rel.startswith("/issues/34/"):
            return []
        if rel.startswith("/actions/runs?"):
            return {"workflow_runs": []}
        return plain(path)
    reader.get = get

    def look():
        j.tower._cached.clear()                 # a fresh GitHub snapshot each time
        state = j.poll()
        task = j.find_task(state, PROJECT, 34)
        return len(task["journal"]), task["attention"]["level"], task["journal_current"]
    assert look() == (7, "warning", True)
    crowd[:] = [{"number": 100 + n, "title": f"Newer {n}", "state": "open", "body": "",
                 "labels": [{"name": "agent-task"}, {"name": "ready"}],
                 "updated_at": f"2027-01-15T09:{n:02d}:00Z", "created_at": "2027-01-15T09:00:00Z"}
                for n in range(25)]
    assert look() == (7, "warning", True)       # beyond the limit: history kept, not parked
    crowd.clear()
    assert look() == (7, "warning", True)
    # Beyond the limit and changed since it was read: unknown, so it still needs you.
    crowd[:] = [{"number": 100 + n, "title": f"Newer {n}", "state": "open", "body": "",
                 "labels": [{"name": "agent-task"}, {"name": "ready"}],
                 "updated_at": f"2027-01-15T09:{n:02d}:00Z", "created_at": "2027-01-15T09:00:00Z"}
                for n in range(25)]
    reader.issue = {**reader.issue, "updated_at": "2027-01-15T08:07:00Z"}
    reader.journal = []
    assert look() == (0, "warning", False)


def test_a_blank_cheap_answer_never_buys_a_second_call():
    """Codex review of 508eeb4, 5: whitespace from the cheap model escalated to the main one."""
    import pytest

    from runtime.jarvis_commands import Assistant, EmptyAnswer
    main, cheap = _Model("big", "Main answer.", 0.01), _Model("small", "   ")
    a = Assistant(main, cheap=cheap, clock=lambda: 1_800_000_000)
    with pytest.raises(EmptyAnswer):
        a.answer("summarise", STATE, {}, {"name": "a.txt", "text": "x"})
    assert len(cheap.prompts) == 1 and not main.prompts
    assert a.usage()["calls"] == 1 and a.usage()["escalated"] == 0


def test_what_needs_me_leaves_parked_backlog_out():
    """Codex review of b1d3f39, 2: the count said zero while the answer listed the parked task."""
    from runtime.jarvis_brain import _compact_state
    from runtime.jarvis_commands import needing_you
    parked = {"id": "task:p#34", "number": 34, "attention": {"level": "info", "reason": "On hold: parked until you release it"}}
    stopped = {"id": "task:p#35", "number": 35, "attention": {"level": "critical", "reason": "Runtime asked for a human"}}
    assert needing_you({"attention": [parked]}) == []
    assert needing_you({"attention": [parked, stopped]}) == [stopped]
    # Filtered before the cut: eleven parked tasks must not push a real one out.
    seen = _compact_state({"attention": [parked] * 11 + [stopped]})["attention"]
    assert [a["number"] for a in seen] == [35] and seen[0]["level"] == "critical"


def test_the_spend_meter_never_shows_an_unknown_cost_as_zero():
    """Codex review of b1d3f39, 4."""
    import json as _json
    import re as _re
    import shutil
    import subprocess
    from pathlib import Path

    from runtime.jarvis_commands import Assistant
    a = Assistant(_Model("m", "An answer.", usd=None), clock=lambda: 1_800_000_000)
    a.answer("hello?", STATE, {})
    a.note_failure()
    assert a.usage() == {"calls": 1, "usd": 0.0, "cheap_calls": 0, "escalated": 0, "unmeasured": 1, "failed": 1}
    if not shutil.which("node"):
        return
    script = Path("runtime/tower_assets/jarvis.js").read_text()
    fn = _re.search(r"function assistantCost\(a\) \{.*?\n  \}\n", script, _re.DOTALL).group(0)
    plural = _re.search(r"const plural = .*?;\n", script).group(0)
    cases = [{"usd": 0, "unmeasured": 1, "failed": 1}, {"usd": 0.012}, {"usd": 0.012, "failed": 2}, {"usd": 0, "failed": 1}]
    out = subprocess.run(["node", "-e", plural + fn + f"console.log(JSON.stringify({_json.dumps(cases)}.map(assistantCost)))"],
                         capture_output=True, text=True, check=True).stdout
    assert _json.loads(out) == ["cost unknown: 1 answer with no cost reported and 1 failed call", "$0.012",
                                "$0.012 known, plus 2 failed calls", "cost unknown: 1 failed call"]
