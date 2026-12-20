"""Invite-only team sign-in with GitHub for Quadrahelm (#166, step 1).

AJ, 19 Dec 2026: people at Ledger's Lab sign in with their GitHub account,
by invitation only, with no billing for now.

- An administrator invites people by GitHub login (``Invites``). Only an
  invited login can finish signing in. Removing an invite ends that person's
  sessions at their next request, because every request checks the invite.
- Sign-in uses the existing Ledger's Lab GitHub App's user authorisation
  (OAuth web flow with ``state`` and PKCE, ``GitHubSignIn``). GitHub only says
  who the person is. Their repositories are shared separately, one by one,
  when they install the App on them.
- A member's session (``TeamSessions``) carries their GitHub id, login and
  role, signed with a secret held only by this process. The user's GitHub
  token stays in this process's memory: it is never sent to the browser,
  logged, or written to a database or ledger.
- Members can reach only the routes in ``MEMBER_PATHS``. Every other route
  stays administrator-only, so a new route cannot open to members by
  accident (deny by default).

The feature is off unless ``LEDGERSLAB_TEAM_SIGNIN=on`` and the App's
``LEDGERSLAB_GITHUB_CLIENT_ID`` and ``LEDGERSLAB_GITHUB_CLIENT_SECRET`` are
set (``team_from_env``).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse

TEAM_COOKIE = "ll_team"
STATE_COOKIE = "ll_oauth"
SESSION_TTL = 12 * 3600
STATE_TTL = 10 * 60
ROLES = ("member", "admin")
LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
API = "https://api.github.com"

# The only routes a member may reach. Everything else needs an administrator.
MEMBER_PATHS = frozenset({"/", "/team.js", "/api/team/me", "/logout"})


class TeamError(ValueError):
    """A team request was refused. Messages never contain tokens."""


def clean_login(value) -> str:
    login = str(value or "").strip().lstrip("@")
    if not LOGIN_RE.fullmatch(login):
        raise TeamError("not a GitHub username")
    return login


def _cookie(header: str | None, name: str) -> str | None:
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


# ------------------------------------------------------------------ invites ---

SCHEMA = """
CREATE TABLE IF NOT EXISTS invites (
  login_key TEXT PRIMARY KEY, login TEXT NOT NULL, github_id INTEGER, role TEXT NOT NULL,
  active INTEGER NOT NULL, invited_by TEXT NOT NULL, invited_at REAL NOT NULL,
  last_seen REAL, removed_at REAL
);
CREATE TABLE IF NOT EXISTS invite_history (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, action TEXT NOT NULL,
  login TEXT NOT NULL, role TEXT, actor TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS invites_one_active_per_person ON invites(github_id)
  WHERE active=1 AND github_id IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS invite_history_no_update BEFORE UPDATE ON invite_history
BEGIN SELECT RAISE(ABORT, 'invite history is append-only'); END;
CREATE TRIGGER IF NOT EXISTS invite_history_no_delete BEFORE DELETE ON invite_history
BEGIN SELECT RAISE(ABORT, 'invite history is append-only'); END;
"""


class Invites:
    """Who may sign in. Matched by GitHub id once known (a login can be
    renamed and then reused by someone else), else by login."""

    def __init__(self, path: str, clock=time.time):
        self.path, self.clock = path, clock
        self._lock = threading.Lock()
        with self._db() as db:
            db.executescript(SCHEMA)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def invite(self, login, role: str, actor: str) -> dict:
        login = clean_login(login)
        if role not in ROLES:
            raise TeamError("role must be member or admin")
        now = self.clock()
        with self._lock, self._db() as db:
            db.execute(
                "INSERT INTO invites(login_key,login,github_id,role,active,invited_by,invited_at)"
                " VALUES (?,?,NULL,?,1,?,?) ON CONFLICT(login_key) DO UPDATE SET login=excluded.login,"
                " role=excluded.role, active=1, invited_by=excluded.invited_by,"
                " invited_at=excluded.invited_at, removed_at=NULL,"
                " github_id=CASE WHEN invites.active=1 THEN invites.github_id ELSE NULL END",
                (login.lower(), login, role, actor[:80], now))
            db.execute("INSERT INTO invite_history(ts,action,login,role,actor) VALUES (?,?,?,?,?)",
                       (now, "invite", login, role, actor[:80]))
        return {"login": login, "role": role}

    def remove(self, login, actor: str) -> bool:
        login = clean_login(login)
        now = self.clock()
        with self._lock, self._db() as db:
            changed = db.execute("UPDATE invites SET active=0, removed_at=? WHERE active=1 AND"
                                 " (login_key=? OR lower(login)=?)",
                                 (now, login.lower(), login.lower())).rowcount
            if changed:
                db.execute("INSERT INTO invite_history(ts,action,login,role,actor) VALUES (?,?,?,NULL,?)",
                           (now, "remove", login, actor[:80]))
        return bool(changed)

    def admit(self, github_id: int, login: str) -> str | None:
        """The role of an invited person signing in, or None.

        The invite for the login they sign in with comes first (so a new
        invite for a renamed account, with a new role, takes effect); an
        unclaimed one is tied to their GitHub id, so a later rename cannot
        pass it to whoever takes the old login. One person keeps one active
        invite: any older one for the same GitHub id is retired."""
        github_id, key = int(github_id), str(login).lower()
        now = self.clock()
        with self._lock, self._db() as db:
            row = db.execute("SELECT * FROM invites WHERE active=1 AND (login_key=? OR lower(login)=?)"
                             " AND (github_id IS NULL OR github_id=?) ORDER BY github_id IS NULL LIMIT 1",
                             (key, key, github_id)).fetchone()
            if row is None:
                row = db.execute("SELECT * FROM invites WHERE active=1 AND github_id=?",
                                 (github_id,)).fetchone()
                if row is None:
                    return None
            older = db.execute("SELECT login FROM invites WHERE active=1 AND github_id=? AND login_key<>?",
                               (github_id, row["login_key"])).fetchall()
            for old in older:
                db.execute("INSERT INTO invite_history(ts,action,login,role,actor) VALUES (?,?,?,NULL,?)",
                           (now, "replaced", old["login"], "sign-in"))
            db.execute("UPDATE invites SET active=0, removed_at=? WHERE active=1 AND github_id=? AND login_key<>?",
                       (now, github_id, row["login_key"]))
            # Show the account's current name, so an administrator can remove it by that name.
            db.execute("UPDATE invites SET github_id=?, login=?, last_seen=? WHERE login_key=?",
                       (github_id, str(login), now, row["login_key"]))
            return row["role"]

    def role_of(self, github_id: int) -> str | None:
        """The current role of a signed-in person, checked on every request."""
        with self._db() as db:
            row = db.execute("SELECT role FROM invites WHERE active=1 AND github_id=?",
                             (int(github_id),)).fetchone()
        return row["role"] if row else None

    def people(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute("SELECT login, role, active, invited_by, invited_at, last_seen, removed_at,"
                              " github_id IS NOT NULL AS signed_in_once FROM invites ORDER BY active DESC,"
                              " login_key").fetchall()
        return [{"login": r["login"], "role": r["role"], "status": (
            "removed" if not r["active"] else "active" if r["signed_in_once"] else "invited"),
            "invited_by": r["invited_by"], "invited_at": r["invited_at"], "last_seen": r["last_seen"],
            "removed_at": r["removed_at"]} for r in rows]


# ----------------------------------------------------------------- sessions ---

class TeamSessions:
    """Signed cookies naming a signed-in person. The GitHub token is kept here,
    in memory, under a random session id; the cookie never carries it."""

    def __init__(self, clock=time.time, secret: bytes | None = None):
        self.clock = clock
        self._secret = secret or secrets.token_bytes(32)
        self._tokens: dict[str, tuple[str | None, float]] = {}  # sid -> (token, expiry)
        self._lock = threading.Lock()

    def _mac(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode(), hashlib.sha256).hexdigest()

    def issue(self, github_id: int, login: str, token: str | None = None) -> str:
        sid = secrets.token_urlsafe(18)
        expiry = int(self.clock()) + SESSION_TTL
        body = base64.urlsafe_b64encode(json.dumps(
            {"sid": sid, "id": int(github_id), "login": login, "exp": expiry},
            separators=(",", ":")).encode()).decode().rstrip("=")
        with self._lock:
            # Every session is listed here, so signing out (``end``) revokes it.
            self._tokens = {k: v for k, v in self._tokens.items() if v[1] > self.clock()}
            self._tokens[sid] = (token, expiry)
        return f"{body}.{self._mac(body)}"

    def read(self, cookie_header: str | None) -> dict | None:
        value = _cookie(cookie_header, TEAM_COOKIE)
        if not value or value.count(".") != 1:
            return None
        body, mac = value.split(".")
        if not hmac.compare_digest(mac, self._mac(body)):
            return None
        try:
            data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("exp"), int) or data["exp"] <= self.clock():
            return None
        with self._lock:
            live = self._tokens.get(str(data.get("sid")))
        if live is None or live[1] <= self.clock():
            return None  # signed out, or issued before a restart
        return {"sid": data.get("sid"), "id": data.get("id"), "login": data.get("login")}

    def token(self, sid: str) -> str | None:
        with self._lock:
            entry = self._tokens.get(sid)
        return entry[0] if entry and entry[1] > self.clock() else None

    def end(self, sid: str | None) -> None:
        with self._lock:
            self._tokens.pop(sid or "", None)


# ------------------------------------------------------------ GitHub sign-in ---

class GitHubSignIn:
    """The OAuth web flow for the GitHub App's user authorisation, with a
    ``state`` bound to this browser and a PKCE verifier.

    Nothing is stored before the person comes back: the state, the verifier
    and the expiry travel in a signed HttpOnly cookie on this browser only,
    so anonymous visitors cannot fill a server-side table and lock others
    out. A state is accepted once (``_used``, pruned as entries expire)."""

    def __init__(self, client_id: str, client_secret: str, transport, clock=time.time,
                 secret: bytes | None = None):
        if not client_id or not client_secret:
            raise TeamError("GitHub sign-in is not configured")
        self.client_id, self._client_secret = client_id, client_secret
        self.transport, self.clock = transport, clock
        self._secret = secret or secrets.token_bytes(32)
        self._used: dict[str, float] = {}
        self._lock = threading.Lock()

    def _sign(self, body: str) -> str:
        return hmac.new(self._secret, b"oauth-state:" + body.encode(), hashlib.sha256).hexdigest()

    def start(self, redirect_uri: str) -> tuple[str, str]:
        """(GitHub's authorise URL, value for the browser-binding cookie)."""
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        body = f"{state}.{verifier}.{int(self.clock()) + STATE_TTL}"
        query = urllib.parse.urlencode({
            "client_id": self.client_id, "redirect_uri": redirect_uri, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "allow_signup": "false"})
        return f"{AUTHORIZE_URL}?{query}", f"{body}.{self._sign(body)}"

    def finish(self, code: str, state: str, binding: str | None, redirect_uri: str) -> tuple[dict, str]:
        """Check the state (this browser only, in time, once), exchange the
        code with the PKCE verifier, and return (GitHub user, token)."""
        now = self.clock()
        parts = (binding or "").split(".")
        refused = TeamError("sign-in expired or was not started here; please start again")
        if len(parts) != 4 or not parts[2].isdigit():
            raise refused
        body = ".".join(parts[:3])
        if (not hmac.compare_digest(parts[3], self._sign(body)) or int(parts[2]) <= now
                or not state or not hmac.compare_digest(parts[0], state)):
            raise refused
        with self._lock:
            self._used = {k: v for k, v in self._used.items() if v > now}
            if state in self._used:
                raise refused
            self._used[state] = int(parts[2])
        verifier = parts[1]
        if not code or len(code) > 200:
            raise TeamError("GitHub did not return a sign-in code")
        form = urllib.parse.urlencode({
            "client_id": self.client_id, "client_secret": self._client_secret, "code": code,
            "redirect_uri": redirect_uri, "code_verifier": verifier}).encode()
        status, raw = self.transport("POST", TOKEN_URL, {
            "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "ledgerslab-quadrahelm"}, form, 20)
        try:
            token = json.loads(raw).get("access_token") if status == 200 else None
        except (ValueError, AttributeError):
            token = None
        if not isinstance(token, str) or not token:
            raise TeamError("GitHub did not accept the sign-in")
        status, raw = self.transport("GET", f"{API}/user", {
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ledgerslab-quadrahelm"}, None, 20)
        try:
            user = json.loads(raw) if status == 200 else None
            github_id, login = int(user["id"]), clean_login(user["login"])
        except (ValueError, TypeError, KeyError, TeamError):
            raise TeamError("GitHub did not say who signed in") from None
        return {"id": github_id, "login": login}, token


def team_from_env(state_path: str, transport, env=os.environ) -> dict | None:
    """The team sign-in parts for hosted mode, or None while it is off."""
    if env.get("LEDGERSLAB_TEAM_SIGNIN", "").strip().lower() not in ("on", "1", "true"):
        return None
    client_id = env.get("LEDGERSLAB_GITHUB_CLIENT_ID", "").strip()
    client_secret = env.get("LEDGERSLAB_GITHUB_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise TeamError("team sign-in needs LEDGERSLAB_GITHUB_CLIENT_ID and LEDGERSLAB_GITHUB_CLIENT_SECRET")
    base = state_path if state_path != ":memory:" else "ledgerslab"
    return {"invites": Invites(f"{base}-team.db"), "sessions": TeamSessions(),
            "github": GitHubSignIn(client_id, client_secret, transport)}
