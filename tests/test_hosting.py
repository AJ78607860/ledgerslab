"""Hosted Control Tower: sign-in, signed ingest and idempotent ledger import."""
import hashlib
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from runtime.control import LocalControlStore
from runtime.control_centre import AdminAuth, ControlCentre
from runtime.hosting import (LedgerImporter, SessionAuth, admin_secret_digest, export_ledger,
                             push_ledger, sign_body, verify_body)
from runtime.store import Store
from runtime.tower import Tower, make_handler

PASSWORD = "correct horse battery"
SECRET = b"s" * 32
HOST = "tower.example.test"


def _ledger(path, spend_cost=0.25, ts=1.0):
    store = Store(str(path))
    cur = store.db.execute(
        "INSERT INTO spend(ts,day,provider,model,task,reserved_usd,actual_usd,input_tokens,"
        "output_tokens,status) VALUES (?,'2026-12-11','openrouter','m','t',1,?,10,5,'settled')",
        (ts, spend_cost))
    run = store.db.execute(
        "INSERT INTO worker_runs(task,agent_id,function,provider,vendor,model,started_at,"
        "heartbeat_at) VALUES ('t','builder','build','openrouter','openai','m',?,?)", (ts, ts))
    store.db.execute("INSERT INTO invocations(spend_id,worker_run_id,status,provider_usage)"
                     " VALUES (?,?,'ok','{}')", (cur.lastrowid, run.lastrowid))
    store.db.commit()
    store.db.close()


def test_session_cookie_signed_and_expiring():
    now = [1000.0]
    auth = SessionAuth(clock=lambda: now[0])
    cookie = f"ll_session={auth.issue()}"
    assert auth.valid(cookie) and auth.valid(f"a=b; {cookie}")
    assert not auth.valid("ll_session=99999999999.deadbeef")
    assert not SessionAuth(clock=lambda: now[0]).valid(cookie)  # other process secret
    now[0] += 12 * 3600 + 1
    assert not auth.valid(cookie)


def test_ingest_signature():
    body = b'{"a":1}'
    assert verify_body(SECRET, body, sign_body(SECRET, body))
    assert not verify_body(SECRET, body + b" ", sign_body(SECRET, body))
    assert not verify_body(b"short", body, sign_body(b"short", body))
    assert not verify_body(SECRET, body, None)


def test_admin_digest_from_password_or_hash():
    assert admin_secret_digest({"LEDGERSLAB_ADMIN_TOKEN": PASSWORD}) == hashlib.sha256(
        PASSWORD.encode()).hexdigest()
    assert admin_secret_digest({"LEDGERSLAB_ADMIN_TOKEN": "short"}) is None
    assert admin_secret_digest({"LEDGERSLAB_ADMIN_TOKEN_SHA256": "ab"}) == "ab"


def test_import_is_idempotent_and_remaps_ids(tmp_path):
    run = tmp_path / "run.db"
    _ledger(run)
    dash = tmp_path / "dash.db"
    importer = LedgerImporter(str(dash))
    _ledger(dash, 9.0, ts=0.5)  # the dashboard already holds an unrelated row (id 1)
    assert importer.import_export(export_ledger(str(run)))["rows_new"] == 3
    _ledger(run, 0.5, ts=2.0)  # cumulative ledger: resent with one new call
    assert importer.import_export(export_ledger(str(run)))["rows_new"] == 3
    db = Store(str(dash)).db
    assert tuple(db.execute("SELECT SUM(actual_usd), COUNT(*) FROM spend").fetchone()) == (9.75, 3)
    # Each imported invocation points at its own imported spend and worker run.
    rows = db.execute("SELECT s.actual_usd, w.started_at FROM invocations i JOIN spend s ON"
                      " s.id=i.spend_id JOIN worker_runs w ON w.id=i.worker_run_id"
                      " ORDER BY s.ts").fetchall()
    assert [tuple(r) for r in rows] == [(9.0, 0.5), (0.25, 1.0), (0.5, 2.0)]


def test_import_rejects_malformed(tmp_path):
    importer = LedgerImporter(str(tmp_path / "dash.db"))
    with pytest.raises(ValueError):
        importer.import_export({"tables": "x"})


def test_push_requires_https_and_long_secret(tmp_path):
    run = tmp_path / "run.db"
    _ledger(run)
    with pytest.raises(ValueError):
        push_ledger(str(run), "http://example.com/api/ingest", SECRET, "s", None)
    with pytest.raises(ValueError):
        push_ledger(str(run), "https://example.com/api/ingest", b"short", "s", None)
    sent = {}

    def transport(method, url, headers, body, timeout):
        sent.update(headers=headers, body=body)
        return 200, b'{"rows_new": 1, "rows_seen": 1}'
    assert push_ledger(str(run), "https://x.test/api/ingest", SECRET, "wf/1/1", transport)[
        "rows_new"] == 1
    assert verify_body(SECRET, sent["body"], sent["headers"]["X-Ledgerslab-Signature"])
    assert json.loads(sent["body"])["source"] == "wf/1/1"


@pytest.fixture
def server(tmp_path):
    state = str(tmp_path / "dash.db")
    Store(state).db.close()
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), state,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()),
                           {"ledgerslab": "AJ78607860/ledgerslab"})
    hosting = {"session": SessionAuth(), "auth": centre.auth, "secure": False,
               "importer": LedgerImporter(state), "ingest_secret": SECRET}
    handler = make_handler(Tower(state, {}, None), {"127.0.0.1", "localhost", HOST}, centre, hosting)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", state
    httpd.shutdown()
    httpd.server_close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _call(base, path, method="GET", body=None, headers=None):
    req = urllib.request.Request(base + path, data=body, method=method,
                                 headers={"Host": HOST, **(headers or {})})
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def test_hosted_pages_require_sign_in(server):
    base, _ = server
    assert _call(base, "/healthz")[0] == 200
    assert _call(base, "/login")[0] == 200
    for script in ("/login.js", "/login-intro.js", "/login-sound.js"):   # the sign-in page's own scripts load before sign-in
        status, headers, body = _call(base, script)
        assert status == 200 and headers["Content-Type"].startswith("text/javascript") and body
    status, headers, _ = _call(base, "/")
    assert status == 303 and headers["Location"] == "/login"
    assert _call(base, "/admin")[0] == 303
    assert _call(base, "/api/control")[0] == 401
    assert _call(base, "/api/overview")[0] == 401


def test_sign_in_then_dashboard_and_controls(server):
    base, _ = server
    login = {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    assert _call(base, "/login", "POST", b'{"token":"wrong password!"}', login)[0] == 401
    assert _call(base, "/login", "POST", json.dumps({"token": PASSWORD}).encode())[0] == 403
    status, headers, _ = _call(base, "/login", "POST", json.dumps({"token": PASSWORD}).encode(),
                               login)
    assert status == 200
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    session = {"Cookie": cookie.split(";")[0]}
    assert _call(base, "/", headers=session)[0] == 200
    assert _call(base, "/api/control", headers=session)[0] == 200
    status, _, raw = _call(base, "/api/overview", headers=session)
    # The overview may gain fields (agents add them under runtime/overview.py,
    # but cannot edit this file), so require the core fields rather than an
    # exact set: an exact set made every new overview field fail here (#55, #59).
    assert status == 200 and set(json.loads(raw)) >= {"active_agents", "tasks", "blockers", "spend"}


def test_ingest_requires_signature_then_records_spend(server):
    base, state = server
    body = json.dumps({"version": 1, "tables": {"spend": [
        {"id": 1, "ts": 1.0, "day": "2026-12-11", "provider": "openrouter", "model": "m",
         "input_tokens": 1, "output_tokens": 1, "actual_usd": 0.1, "status": "settled"}]},
        "source": "wf/1/1"}).encode()
    assert _call(base, "/api/ingest", "POST", body)[0] == 401
    assert _call(base, "/api/ingest", "POST", body,
                 {"X-Ledgerslab-Signature": sign_body(b"x" * 32, body)})[0] == 401
    status, _, raw = _call(base, "/api/ingest", "POST", body,
                           {"X-Ledgerslab-Signature": sign_body(SECRET, body)})
    assert status == 200 and json.loads(raw)["rows_new"] == 1
    assert Store(state).db.execute("SELECT SUM(actual_usd) FROM spend").fetchone()[0] == 0.1


def test_public_hosts_accepts_one_name_or_a_list():
    from runtime.tower import public_hosts
    assert public_hosts(None) == set() and public_hosts("") == set()
    assert public_hosts("Tower.Example.test") == {"tower.example.test"}
    assert public_hosts(" app.example.test , ,old.onrender.com") == {
        "app.example.test", "old.onrender.com"}


def test_hosted_mode_answers_on_custom_domain_and_platform_host(monkeypatch):
    from runtime.__main__ import _public_hosts
    monkeypatch.delenv("LEDGERSLAB_TOWER_HOST", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_HOSTNAME", raising=False)
    assert _public_hosts() is None
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", "old.onrender.com")
    assert _public_hosts() == "old.onrender.com"
    monkeypatch.setenv("LEDGERSLAB_TOWER_HOST", "App.Example.test")
    assert _public_hosts() == "app.example.test,old.onrender.com"
    monkeypatch.setenv("LEDGERSLAB_TOWER_HOST", "app.example.test, old.onrender.com")
    assert _public_hosts() == "app.example.test,old.onrender.com"


def test_unlisted_host_is_still_refused(tmp_path):
    from runtime.tower import public_hosts
    state = str(tmp_path / "ledger.db")
    allowed = {"127.0.0.1", "localhost"} | public_hosts("app.example.test,old.onrender.com")
    handler = make_handler(Tower(state, {}, None), allowed)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        for host, ok in (("app.example.test", True), ("old.onrender.com", True),
                         ("evil.example.test", False)):
            req = urllib.request.Request(base + "/api/overview", headers={"Host": host})
            try:
                with urllib.request.urlopen(req) as resp:
                    status = resp.status
            except urllib.error.HTTPError as exc:
                status = exc.code
            assert (status != 403) is ok, (host, status)
    finally:
        httpd.shutdown()
