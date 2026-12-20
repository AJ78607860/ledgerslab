"""Invite-only team sign-in with GitHub (#166, step 1): invites, sessions,
the OAuth flow with state and PKCE, and members reaching only their routes."""
import base64
import hashlib
import json
import re
import sqlite3
import threading
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from runtime.control import LocalControlStore
from runtime.control_centre import AdminAuth, ControlCentre
from runtime.hosting import LedgerImporter, SessionAuth
from runtime.store import Store
from runtime.team import (MEMBER_PATHS, GitHubSignIn, Invites, TeamError, TeamSessions,
                          clean_login, team_from_env)
from runtime.tower import Tower, make_handler

from tests.test_hosting import HOST, PASSWORD, SECRET, _call

USER_TOKEN = "ghu_" + "T" * 36
USERS = {"code-sam": {"id": 101, "login": "sam-ledgerslab"},
         "code-alex": {"id": 202, "login": "alex-dev"},
         "code-aj": {"id": 218475713, "login": "AJ78607860"}}


class FakeGitHub:
    """GitHub's token and user endpoints, recording what was sent."""

    def __init__(self):
        self.sent = []
        self.codes = {}

    def __call__(self, method, url, headers, body, timeout):
        self.sent.append((method, url, headers, body))
        if url.endswith("/login/oauth/access_token"):
            form = dict(urllib.parse.parse_qsl(body.decode()))
            user = USERS.get(form.get("code"))
            if user is None:
                return 200, b'{"error":"bad_verification_code"}'
            self.codes[USER_TOKEN + user["login"]] = (user, form["code_verifier"])
            return 200, json.dumps({"access_token": USER_TOKEN + user["login"]}).encode()
        if url.endswith("/user"):
            token = headers["Authorization"].removeprefix("Bearer ")
            user, _ = self.codes[token]
            return 200, json.dumps(user).encode()
        return 404, b"{}"


# ------------------------------------------------------------------ units ---

def test_logins_are_checked():
    assert clean_login(" @Sam-Dev ") == "Sam-Dev"
    for bad in ("", "-sam", "sam-", "sa--m", "a" * 40, "sam dev", "sam/x", None):
        with pytest.raises(TeamError):
            clean_login(bad)


def test_invites_bind_the_github_id_on_first_sign_in(tmp_path):
    invites = Invites(str(tmp_path / "t.db"))
    assert invites.admit(1, "sam") is None
    invites.invite("Sam", "member", "aj")
    assert invites.admit(1, "SAM") == "member"
    assert invites.role_of(1) == "member"
    # The login was renamed and taken by someone else: the invite stays with id 1.
    assert invites.admit(2, "sam") is None
    assert invites.admit(1, "sam-renamed") == "member"
    assert [p["status"] for p in invites.people()] == ["active"]
    assert invites.remove("sam", "aj") and not invites.remove("sam", "aj")
    assert invites.role_of(1) is None and invites.admit(1, "sam") is None
    assert invites.people()[0]["status"] == "removed"
    with pytest.raises(TeamError):
        invites.invite("x", "owner", "aj")


def test_invite_history_is_append_only(tmp_path):
    path = str(tmp_path / "t.db")
    invites = Invites(path)
    invites.invite("sam", "member", "aj")
    invites.remove("sam", "aj")
    db = sqlite3.connect(path)
    assert [r[0] for r in db.execute("SELECT action FROM invite_history ORDER BY seq")] == ["invite", "remove"]
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("DELETE FROM invite_history")
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("UPDATE invite_history SET actor='x'")


def test_session_cookie_is_signed_expires_and_never_holds_the_token():
    now = [1000.0]
    sessions = TeamSessions(clock=lambda: now[0])
    value = sessions.issue(101, "sam", USER_TOKEN)
    assert USER_TOKEN not in value and USER_TOKEN not in base64.urlsafe_b64decode(
        value.split(".")[0] + "==").decode()
    who = sessions.read(f"x=y; ll_team={value}")
    assert who["id"] == 101 and who["login"] == "sam"
    assert sessions.token(who["sid"]) == USER_TOKEN
    body, mac = value.split(".")
    forged = base64.urlsafe_b64encode(json.dumps({"sid": "s", "id": 1, "login": "aj", "exp": 9e9}).encode()
                                      ).decode().rstrip("=")
    assert sessions.read(f"ll_team={forged}.{mac}") is None
    assert TeamSessions(clock=lambda: now[0]).read(f"ll_team={value}") is None  # another process
    now[0] += 12 * 3600 + 1
    assert sessions.read(f"ll_team={value}") is None and sessions.token(who["sid"]) is None


def test_sign_in_state_is_one_time_bound_and_uses_pkce():
    github = FakeGitHub()
    now = [0.0]
    flow = GitHubSignIn("Iv1.client", "client-secret", github, clock=lambda: now[0])
    url, binding = flow.start("https://app.test/auth/github/callback")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert query["code_challenge_method"] == "S256" and "client_secret" not in url
    with pytest.raises(TeamError):  # another browser
        flow.finish("code-sam", query["state"], "not-the-binding", "https://app.test/auth/github/callback")
    url, binding = flow.start("https://app.test/auth/github/callback")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    user, token = flow.finish("code-sam", query["state"], binding, "https://app.test/auth/github/callback")
    assert user == {"id": 101, "login": "sam-ledgerslab"} and token
    _, verifier = github.codes[token]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip(
        "=") == query["code_challenge"]
    with pytest.raises(TeamError):  # replayed
        flow.finish("code-sam", query["state"], binding, "https://app.test/auth/github/callback")
    url, binding = flow.start("https://app.test/auth/github/callback")
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    now[0] += 601
    with pytest.raises(TeamError):  # expired
        flow.finish("code-sam", state, binding, "https://app.test/auth/github/callback")


def test_team_sign_in_is_off_unless_switched_on_and_configured(tmp_path):
    state = str(tmp_path / "s.db")
    assert team_from_env(state, None, {}) is None
    assert team_from_env(state, None, {"LEDGERSLAB_GITHUB_CLIENT_ID": "a",
                                       "LEDGERSLAB_GITHUB_CLIENT_SECRET": "b"}) is None
    with pytest.raises(TeamError):
        team_from_env(state, None, {"LEDGERSLAB_TEAM_SIGNIN": "on", "LEDGERSLAB_GITHUB_CLIENT_ID": "a"})
    team = team_from_env(state, None, {"LEDGERSLAB_TEAM_SIGNIN": "on", "LEDGERSLAB_GITHUB_CLIENT_ID": "a",
                                       "LEDGERSLAB_GITHUB_CLIENT_SECRET": "b"})
    assert set(team) == {"invites", "sessions", "github"}


# ------------------------------------------------------------------ hosted ---

@pytest.fixture
def hosted(tmp_path):
    state = str(tmp_path / "dash.db")
    Store(state).db.close()
    centre = ControlCentre(LocalControlStore(str(tmp_path / "control.db")), state,
                           AdminAuth(hashlib.sha256(PASSWORD.encode()).hexdigest()),
                           {"ledgerslab": "AJ78607860/ledgerslab"})
    github = FakeGitHub()
    team = {"invites": Invites(str(tmp_path / "team.db")), "sessions": TeamSessions(),
            "github": GitHubSignIn("Iv1.client", "client-secret", github)}
    hosting = {"session": SessionAuth(), "auth": centre.auth, "secure": False,
               "importer": LedgerImporter(state), "ingest_secret": SECRET, "team": team}
    handler = make_handler(Tower(state, {}, None), {"127.0.0.1", "localhost", HOST}, centre, hosting)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{httpd.server_address[1]}", "team": team, "github": github,
           "tmp": tmp_path}
    httpd.shutdown()
    httpd.server_close()


def _call_raw_callback(base, code):
    import urllib.request
    _, headers, _ = _call(base, "/auth/github")
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(headers["Location"]).query))["state"]
    binding = headers["Set-Cookie"].split(";")[0]
    req = urllib.request.Request(base + f"/auth/github/callback?code={code}&state={state}",
                                 headers={"Host": HOST, "Cookie": binding, "Sec-Fetch-Site": "cross-site"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        cookies = resp.headers.get_all("Set-Cookie") or []
        return resp.status, cookies, resp.read()


def _member_cookie(hosted, login="sam-ledgerslab", code="code-sam", role="member"):
    hosted["team"]["invites"].invite(login, role, "aj")
    status, cookies, body = _call_raw_callback(hosted["base"], code)
    assert status == 200 and b'url=/"' in body
    team = [c for c in cookies if c.startswith("ll_team=") and "Max-Age=0" not in c]
    assert len(team) == 1 and "SameSite=Strict" in team[0] and "HttpOnly" in team[0]
    return {"Cookie": team[0].split(";")[0]}


def test_sign_in_button_shows_only_when_on(hosted):
    assert json.loads(_call(hosted["base"], "/auth/github/status")[2]) == {"on": True}


def test_uninvited_person_is_refused_and_gets_no_session(hosted):
    status, cookies, body = _call_raw_callback(hosted["base"], "code-alex")
    assert status == 200 and b"/login?team=not-invited&as=alex-dev" in body
    assert not [c for c in cookies if c.startswith("ll_team=") and "Max-Age=0" not in c]


def test_forged_or_replayed_callback_is_refused(hosted):
    base = hosted["base"]
    hosted["team"]["invites"].invite("sam-ledgerslab", "member", "aj")
    status, headers, body = _call(base, "/auth/github/callback?code=code-sam&state=made-up",
                                  headers={"Cookie": "ll_oauth=x"})
    assert status == 200 and b"team=failed" in body and "ll_team=" not in headers.get("Set-Cookie", "")


def test_member_reaches_only_member_routes(hosted):
    base = hosted["base"]
    member = _member_cookie(hosted)
    status, _, body = _call(base, "/", headers=member)
    assert status == 200 and b"team.js" in body
    assert _call(base, "/team.js", headers=member)[0] == 200
    me = json.loads(_call(base, "/api/team/me", headers=member)[2])
    assert me == {"login": "sam-ledgerslab", "role": "member", "via": "github"}
    for path in ("/api/control", "/api/overview", "/api/snapshot", "/api/jarvis/state",
                 "/api/team/people", "/api/task?project=x&number=1"):
        assert _call(base, path, headers=member)[0] == 403, path
    for path in ("/admin", "/tower", "/jarvis.js", "/admin.js", "/tower.js"):
        status, headers, _ = _call(base, path, headers=member)
        assert status == 303 and headers["Location"] == "/", path
    post = {**member, "Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    for path in ("/api/control/change", "/api/jarvis/ask", "/api/jarvis/voice/transcribe",
                 "/api/team/people"):
        assert _call(base, path, "POST", b'{"change":{}}', post)[0] == 403, path


def test_every_route_is_closed_to_members_unless_listed():
    """Deny by default: every path the Tower names stays administrator-only
    unless it is in MEMBER_PATHS, so a new route can't open by accident."""
    source = (Path(__file__).resolve().parents[1] / "runtime" / "tower.py").read_text()
    paths = set(re.findall(r'"(/api/[a-z0-9_/-]+)"', source))
    assert paths, "no routes found"
    opened = {p for p in paths if p in MEMBER_PATHS}
    assert opened == {"/api/team/me"}
    assert MEMBER_PATHS == {"/", "/team.js", "/api/team/me", "/logout"}


def test_removing_the_invite_ends_the_session_at_the_next_request(hosted):
    base = hosted["base"]
    member = _member_cookie(hosted)
    assert _call(base, "/api/team/me", headers=member)[0] == 200
    hosted["team"]["invites"].remove("sam-ledgerslab", "aj")
    assert _call(base, "/api/team/me", headers=member)[0] == 401
    status, headers, _ = _call(base, "/", headers=member)
    assert status == 303 and headers["Location"] == "/login"


def test_invited_administrator_is_an_administrator(hosted):
    base = hosted["base"]
    admin = _member_cookie(hosted, "AJ78607860", "code-aj", "admin")
    assert _call(base, "/api/control", headers=admin)[0] == 200
    status, _, body = _call(base, "/", headers=admin)
    assert status == 200 and b"team.js" not in body


def test_administrator_invites_and_removes_people(hosted):
    base = hosted["base"]
    login = {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    status, headers, _ = _call(base, "/login", "POST", json.dumps({"token": PASSWORD}).encode(), login)
    admin = {"Cookie": headers["Set-Cookie"].split(";")[0]}
    post = {**admin, **login}
    assert _call(base, "/api/team/people", "POST", b'{"action":"invite","login":"priya-k"}', post)[0] == 200
    assert _call(base, "/api/team/people", "POST", b'{"action":"invite","login":"bad login"}', post)[0] == 400
    assert _call(base, "/api/team/people", "POST", b'{"action":"invite","login":"x"}', admin)[0] == 403
    people = json.loads(_call(base, "/api/team/people", headers=admin)[2])["people"]
    assert [(p["login"], p["status"], p["role"]) for p in people] == [("priya-k", "invited", "member")]
    assert json.loads(_call(base, "/api/team/people", "POST", b'{"action":"remove","login":"priya-k"}',
                            post)[2]) == {"removed": True}
    assert _call(base, "/api/team/people")[0] in (401, 403)


def test_sign_out_ends_the_member_session(hosted):
    base = hosted["base"]
    member = _member_cookie(hosted)
    who = hosted["team"]["sessions"].read(member["Cookie"])
    assert hosted["team"]["sessions"].token(who["sid"])
    status, headers, _ = _call(base, "/logout", "POST", None,
                               {**member, "X-Requested-With": "ledgerslab-admin"})
    assert status == 200
    assert hosted["team"]["sessions"].token(who["sid"]) is None
    # The same cookie, replayed after signing out, no longer works.
    assert _call(base, "/api/team/me", headers=member)[0] == 401
    status, headers, _ = _call(base, "/", headers=member)
    assert status == 303 and headers["Location"] == "/login"


def test_the_user_token_never_leaves_the_process(hosted):
    base = hosted["base"]
    member = _member_cookie(hosted)
    seen = b""
    for path in ("/", "/api/team/me", "/team.js"):
        status, headers, body = _call(base, path, headers=member)
        seen += body + json.dumps(headers).encode()
    seen += member["Cookie"].encode()
    for path in Path(hosted["tmp"]).rglob("*"):
        if path.is_file():
            seen += path.read_bytes()
    assert USER_TOKEN.encode() not in seen


def test_a_new_invite_for_a_renamed_account_takes_over(tmp_path):
    """QA #167: Sam was invited as sam-old (member), renamed, and was invited
    again as sam-new (admin). The new invite's role applies, the old one is
    retired, and removing sam-new ends access."""
    invites = Invites(str(tmp_path / "t.db"))
    invites.invite("sam-old", "member", "aj")
    assert invites.admit(1, "sam-old") == "member"
    invites.invite("sam-new", "admin", "aj")
    assert invites.admit(1, "sam-new") == "admin" and invites.role_of(1) == "admin"
    assert {p["login"]: p["status"] for p in invites.people()} == {"sam-new": "active", "sam-old": "removed"}
    assert invites.remove("sam-new", "aj") and invites.role_of(1) is None


def test_removing_by_the_accounts_current_name_works(tmp_path):
    """A person renamed on GitHub after being invited: the list shows their
    current name, and removing them by it works."""
    invites = Invites(str(tmp_path / "t.db"))
    invites.invite("sam-old", "member", "aj")
    assert invites.admit(1, "sam-old") == "member"
    assert invites.admit(1, "sam-new") == "member"  # same GitHub id, new name
    assert [p["login"] for p in invites.people()] == ["sam-new"]
    assert invites.remove("sam-new", "aj") and invites.role_of(1) is None


def test_one_active_invite_per_github_id_is_enforced(tmp_path):
    path = str(tmp_path / "t.db")
    invites = Invites(path)
    invites.invite("a", "member", "aj")
    invites.invite("b", "member", "aj")
    invites.admit(7, "a")
    with pytest.raises(sqlite3.IntegrityError):
        with sqlite3.connect(path) as db:
            db.execute("UPDATE invites SET github_id=7 WHERE login_key='b'")


def test_anonymous_visitors_cannot_lock_out_sign_in():
    """QA #167: nothing is stored server-side before the person returns, so
    many anonymous starts can't fill a table and refuse everyone else."""
    github = FakeGitHub()
    flow = GitHubSignIn("Iv1.client", "client-secret", github)
    for _ in range(2000):
        flow.start("https://app.test/auth/github/callback")
    url, binding = flow.start("https://app.test/auth/github/callback")
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    assert flow.finish("code-sam", state, binding, "https://app.test/auth/github/callback")[0]["id"] == 101
    # The binding cookie is signed: changing its verifier or expiry is refused.
    url, binding = flow.start("https://app.test/auth/github/callback")
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    s, v, exp, mac = binding.split(".")
    for forged in (f"{s}.{v}x.{exp}.{mac}", f"{s}.{v}.{int(exp) + 9999}.{mac}", f"{s}.{v}.{exp}"):
        with pytest.raises(TeamError):
            flow.finish("code-sam", state, forged, "https://app.test/auth/github/callback")


def test_members_get_no_administrator_route_by_request(hosted):
    """Deny by default, by real requests: every route and page the Tower
    names, GET and POST, refused to a member unless in MEMBER_PATHS."""
    base = hosted["base"]
    member = _member_cookie(hosted)
    source = (Path(__file__).resolve().parents[1] / "runtime" / "tower.py").read_text()
    paths = set(re.findall(r'"(/(?:api|admin|tower|login|logout)[a-z0-9_/.-]*)"', source))
    paths |= {"/" + f.name for f in (Path(__file__).resolve().parents[1] / "runtime" / "tower_assets").glob("*.*")}
    public = {"/login", "/login.js", "/login-intro.js", "/login-sound.js", "/login.css", "/admin.css", "/theme.js", "/jarvis-mark.svg", "/team.html"}
    checked = 0
    for path in sorted(paths - MEMBER_PATHS - public):
        status = _call(base, path, headers=member)[0]
        assert status in (303, 403, 404, 405), (path, status)
        post = {**member, "Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
        if path not in ("/logout", "/login", "/api/ingest"):
            status = _call(base, path, "POST", b"{}", post)[0]
            assert status in (401, 403, 404, 405), ("POST", path, status)
        checked += 1
    assert checked >= 15
    assert _call(base, "/api/team/me", "POST", b"{}", {**member, "Content-Type": "application/json",
                                                         "X-Requested-With": "ledgerslab-admin"})[0] == 405
