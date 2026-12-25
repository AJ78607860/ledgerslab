"""GitHub App authentication with enforced read-only installation tokens.

The App ID, installation ID, private key and repository names come only from
the environment (GitHub Actions secrets or variables). Reports produced here
contain booleans, counts and permission names; never IDs, names or tokens.
"""
from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import asdict, dataclass, field
from urllib.parse import quote

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .providers import Transport, urllib_transport

API = "https://api.github.com"
READ_LEVELS = {"read", "none"}
# Permissions a read-only reviewer may use. Anything else is dropped from the
# token request, and every requested permission is downgraded to "read".
READ_SCOPES = ("metadata", "contents", "pull_requests", "issues", "checks", "statuses",
               "actions", "actions_variables")   # each only when the App was granted it


class AppAuthError(Exception):
    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status       # the HTTP status, when GitHub answered with one


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id: str, private_key_pem: str, now: float | None = None) -> str:
    """RS256 JWT for the App. ``iat`` is backdated 60s for clock drift and
    the token lives for at most nine minutes (GitHub's ceiling is ten)."""
    now = int(time.time() if now is None else now)
    key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise AppAuthError("private key is not RSA")
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = _b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)}).encode())
    signing_input = f"{header}.{claims}".encode()
    sig = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{claims}.{_b64(sig)}"


def normalise_private_key(raw: str) -> tuple[str, str]:
    """Accept the App key as stored in common secret formats and return
    (PEM, format). Formats: PEM; PEM with literal "\\n"; base64 of a PEM;
    the bare base64 body of a PKCS#1 or PKCS#8 key. The key is validated by
    loading it; errors never include key material."""
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        raise AppAuthError("App private key not configured")
    candidates = []
    if "-----BEGIN" in text:
        fmt = "pem"
        if "\\n" in text:
            text, fmt = text.replace("\\r", "").replace("\\n", "\n"), "pem-escaped-newlines"
        candidates.append((text, fmt))
        # PEM flattened onto one line (newlines turned into spaces) or with
        # stray whitespace: rebuild it from its label and base64 body.
        m = re.search(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", text, re.S)
        if m:
            body = "".join(m.group(2).split())
            body = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
            candidates.append((f"-----BEGIN {m.group(1)}-----\n{body}\n-----END {m.group(1)}-----\n",
                               "pem-reflowed"))
    else:
        compact = "".join(text.split())
        try:
            decoded = base64.b64decode(compact, validate=True)
        except ValueError:
            raise AppAuthError("App private key is not PEM or base64") from None
        if b"-----BEGIN" in decoded:
            candidates.append((decoded.decode("utf-8", "replace").strip(), "base64-pem"))
        else:
            body = "\n".join(compact[i:i + 64] for i in range(0, len(compact), 64))
            for label in ("RSA PRIVATE KEY", "PRIVATE KEY"):
                candidates.append((f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n",
                                   "bare-base64-body"))
    for pem, fmt in candidates:
        try:
            key = serialization.load_pem_private_key(pem.encode(), password=None)
        except (ValueError, TypeError):
            continue
        if isinstance(key, rsa.RSAPrivateKey):
            return pem, fmt
    raise AppAuthError("App private key could not be parsed as an RSA key")


class GitHubApp:
    def __init__(self, app_id: str, private_key_pem: str,
                 transport: Transport = urllib_transport, clock=time.time):
        if not app_id or not str(app_id).strip():
            raise AppAuthError("App ID not configured")
        self._pem, self.key_format = normalise_private_key(private_key_pem)
        self._app_id = str(app_id).strip()
        self.transport = transport
        self.clock = clock

    def __repr__(self):
        return "GitHubApp(<redacted>)"

    def _call(self, method, path, token, scheme="Bearer", body=None):
        headers = {"Authorization": f"{scheme} {token}",
                   "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "ledgerslab-runtime"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, raw = self.transport(method, API + path, headers, data, 30.0)
        if status >= 400:
            raise AppAuthError(f"GitHub {method} {path.split('/')[1]} returned HTTP {status}")
        return json.loads(raw) if raw else {}

    def _jwt(self):
        return app_jwt(self._app_id, self._pem, self.clock())

    def app(self) -> dict:
        return self._call("GET", "/app", self._jwt())

    def installations(self) -> list[dict]:
        return self._call("GET", "/app/installations?per_page=100", self._jwt())

    def readonly_token(self, installation: dict,
                       repository: str | None = None) -> "InstallationClient":
        """Mint an installation token restricted to read permissions and,
        when ``repository`` (owner/name) is given, to that one repository."""
        granted = installation.get("permissions") or {}
        wanted = {k: "read" for k in READ_SCOPES if k in granted}
        if not wanted:
            raise AppAuthError("installation grants no readable permissions")
        body = {"permissions": wanted}
        if repository:
            body["repositories"] = [repository.split("/", 1)[1]]
        resp = self._call("POST", f"/app/installations/{int(installation['id'])}/access_tokens",
                          self._jwt(), body=body)
        perms = resp.get("permissions") or {}
        writable = sorted(k for k, v in perms.items() if v not in READ_LEVELS)
        if writable:
            raise AppAuthError("token carries write permissions: " + ", ".join(writable))
        repos = resp.get("repositories")
        if repository and (repos is None or [
                r.get("full_name", "").lower() for r in repos] != [repository.lower()]):
            raise AppAuthError("token not restricted to the target repository")
        return InstallationClient(resp["token"], perms, self.transport)

    def all_installations(self) -> list[dict]:
        out, page = [], 1
        while True:
            batch = self._call("GET", f"/app/installations?per_page=100&page={page}", self._jwt())
            out.extend(batch)
            if len(batch) < 100 or page >= 100:
                return out
            page += 1

    def installation_repositories(self, installation: dict) -> list[dict]:
        """Repositories the customer authorised for one installation, read
        with a short-lived read-only token that is discarded afterwards."""
        client = self.readonly_token(installation)
        out, page = [], 1
        while True:
            batch = client.get(f"/installation/repositories?per_page=100&page={page}") or {}
            repos = batch.get("repositories", [])
            out.extend(repos)
            if len(repos) < 100 or page >= 50:
                return out
            page += 1


WRITE_REQUIRED = ("contents", "pull_requests", "issues")
WRITE_SCOPES = {"metadata": "read", "contents": "write", "pull_requests": "write",
                "issues": "write", "checks": "read", "statuses": "write"}


def select_installation(app: "GitHubApp", installation_id: str | None) -> dict:
    installs = app.installations()
    if installation_id:
        chosen = [i for i in installs if str(i.get("id")) == str(installation_id).strip()]
    else:
        chosen = installs if len(installs) == 1 else []
    if len(chosen) != 1:
        raise AppAuthError("could not select exactly one installation")
    return chosen[0]


def write_client(app: "GitHubApp", installation: dict, repo_full: str,
                 statuses_write: bool = False, contents_write: bool = True) -> "WriteClient":
    """Token scoped to one repository with only the write permissions the
    agents need. Workflow, administration and secret permissions are never
    requested and the token is refused if it carries any of them.
    ``contents_write=False`` asks for a token that can't change code: for a
    client that only comments, labels and sets the commit status."""
    granted = installation.get("permissions") or {}
    missing = [k for k in WRITE_REQUIRED if granted.get(k) != "write"]
    if missing:
        raise AppAuthError("App lacks write permission: " + ", ".join(sorted(missing)))
    # Status write is opt-in: only the enabled QA publisher asks for it, and only
    # when the App was granted it. Without it QA falls back to labels.
    def level(k, v):
        if k == "statuses":
            return "write" if statuses_write and granted.get(k) == "write" else "read"
        if k == "contents" and not contents_write:
            return "read"
        return v if v != "write" or granted.get(k) == "write" else "read"
    wanted = {k: level(k, v) for k, v in WRITE_SCOPES.items() if k in granted}
    resp = app._call("POST", f"/app/installations/{int(installation['id'])}/access_tokens",
                     app._jwt(), body={"permissions": wanted,
                                       "repositories": [repo_full.split("/", 1)[1]]})
    perms = resp.get("permissions") or {}
    # Nothing beyond the exact request: a write the request did not ask for
    # (status write on a read request included) refuses the token.
    extra = sorted(k for k, v in perms.items()
                   if v not in READ_LEVELS and wanted.get(k) != "write")
    if extra:
        raise AppAuthError("token carries unexpected write permissions: " + ", ".join(extra))
    repos = resp.get("repositories")
    if repos is not None and [r.get("full_name", "").lower() for r in repos] != [
            repo_full.lower()]:
        raise AppAuthError("token not restricted to the target repository")
    return WriteClient(resp["token"], perms, app.transport, repo_full)


class InstallationClient:
    """Read-only GitHub client. Only GET requests are possible."""

    def __init__(self, token: str, permissions: dict, transport: Transport):
        self._token = token
        self.permissions = dict(permissions)
        self.transport = transport

    def __repr__(self):
        return "InstallationClient(<redacted>)"

    def get(self, path: str):
        headers = {"Authorization": f"token {self._token}",
                   "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "ledgerslab-runtime"}
        status, raw = self.transport("GET", API + path, headers, None, 30.0)
        if status >= 400:
            raise AppAuthError(f"GitHub GET returned HTTP {status}", status)
        return json.loads(raw) if raw else None

    def get_text(self, path: str, accept: str) -> str:
        headers = {"Authorization": f"token {self._token}", "Accept": accept,
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ledgerslab-runtime"}
        status, raw = self.transport("GET", API + path, headers, None, 30.0)
        if status >= 400:
            raise AppAuthError(f"GitHub GET returned HTTP {status}", status)
        return raw.decode("utf-8", "replace")

    def repositories(self) -> list[dict]:
        return self.get("/installation/repositories?per_page=100").get("repositories", [])

    def repo_path(self, full_name: str) -> str:
        owner, name = full_name.split("/", 1)
        return f"/repos/{quote(owner)}/{quote(name)}"


@dataclass
class Verification:
    private_key_format: str | None = None
    app_authenticated: bool = False
    installations_visible: int = 0
    installation_id_configured: bool = False
    installation_matches_config: bool | None = None
    installation_permission_levels: dict = field(default_factory=dict)
    installation_write_permissions: list = field(default_factory=list)
    readonly_token_issued: bool = False
    token_permission_levels: dict = field(default_factory=dict)
    repositories_visible: int = 0
    target_repository_configured: bool = False
    target_repository_visible: bool | None = None
    repository_read_ok: bool = False
    write_attempted: bool = False  # always False: no write calls exist here
    error: str | None = None

    @property
    def read_only_verified(self) -> bool:
        return (self.app_authenticated and self.readonly_token_issued
                and self.repository_read_ok and self.error is None
                and self.installation_matches_config is not False
                and self.target_repository_visible is not False)

    def as_dict(self) -> dict:
        d = asdict(self)
        d["read_only_verified"] = self.read_only_verified
        return d


def verify_readonly(app: GitHubApp, installation_id: str | None = None,
                    repository: str | None = None) -> tuple[Verification, InstallationClient | None]:
    """Authenticate, select the installation and prove read access.

    Write permissions granted to the installation are reported (they would
    contradict the read-only configuration) but the token is always
    down-scoped to read, and no write request is ever made.
    """
    v = Verification(installation_id_configured=bool(installation_id),
                     target_repository_configured=bool(repository),
                     private_key_format=getattr(app, "key_format", None))
    client = None
    try:
        app.app()
        v.app_authenticated = True
        installs = app.installations()
        v.installations_visible = len(installs)
        if installation_id:
            chosen = [i for i in installs if str(i.get("id")) == str(installation_id).strip()]
            v.installation_matches_config = bool(chosen)
        else:
            chosen = installs if len(installs) == 1 else []
        if len(chosen) != 1:
            raise AppAuthError("could not select exactly one installation"
                               + ("" if installation_id else
                                  " (set CALIBER_INSTALLATION_ID when there are several)"))
        inst = chosen[0]
        perms = inst.get("permissions") or {}
        v.installation_permission_levels = dict(sorted(perms.items()))
        v.installation_write_permissions = sorted(
            k for k, lvl in perms.items() if lvl not in READ_LEVELS)
        client = app.readonly_token(inst)
        v.readonly_token_issued = True
        v.token_permission_levels = dict(sorted(client.permissions.items()))
        repos = client.repositories()
        v.repositories_visible = len(repos)
        names = {r.get("full_name", "").lower() for r in repos}
        if repository:
            v.target_repository_visible = repository.strip().lower() in names
            target = repository.strip()
        else:
            target = repos[0]["full_name"] if len(repos) == 1 else None
        if target and (not repository or v.target_repository_visible):
            client.get(client.repo_path(target))
            v.repository_read_ok = True
        elif not target:
            raise AppAuthError("several repositories visible; set CALIBER_REPOSITORY")
    except AppAuthError as exc:
        v.error = str(exc)
    except Exception as exc:  # report type only; messages may echo data
        v.error = type(exc).__name__
    return v, client


class WriteClient(InstallationClient):
    """Write access limited to an allow-list of endpoints on one repository:
    open a pull request, comment, post a non-approving review, add labels and
    request a human review."""

    ALLOWED = (
        ("POST", re.compile(r"^/pulls$")),
        ("POST", re.compile(r"^/issues/\d+/comments$")),
        ("POST", re.compile(r"^/pulls/\d+/reviews$")),
        ("POST", re.compile(r"^/issues/\d+/labels$")),
        ("POST", re.compile(r"^/pulls/\d+/requested_reviewers$")),
        # Autonomous staging mode only (see merge_base below).
        ("PUT", re.compile(r"^/pulls/\d+/merge$")),
        ("PATCH", re.compile(r"^/issues/\d+$")),
        ("POST", re.compile(r"^/git/refs$")),
        ("PATCH", re.compile(r"^/git/refs/heads/agent/issue-\d+$")),
        # Release Ledger's Lab's own claim label on a repository it joins as
        # a peer, and nothing else.
        ("DELETE", re.compile(r"^/issues/\d+/labels/working%3Aledgerslab$")),
        ("POST", re.compile(r"^/issues$")),  # the collective-memory issue only
        # Clearing the hold once a task's agent PR has been merged.
        ("DELETE", re.compile(r"^/issues/\d+/labels/needs-human$")),
        # Quadrahelm QA's pull request status (runtime/pr_status.py): its own
        # labels, one commit status and its own status comment, edited in place.
        ("DELETE", re.compile(r"^/issues/\d+/labels/qa%3A(pending|reviewing|changes|fixing|last-review-passed|pass|needs-human)$")),
        ("DELETE", re.compile(r"^/issues/\d+/labels/(review%3A1|review%3A2|cto%3Afinal|needs-aj)$")),
        ("POST", re.compile(r"^/statuses/[0-9a-f]{40}$")),
        ("PATCH", re.compile(r"^/issues/comments/\d+$")),
    )
    # The one branch this client may merge into or create. None: no merges.
    merge_base: str | None = None
    # Quadrahelm QA's label publisher: only a client the enabled QA publisher
    # marks may remove QA's own labels. Every other client is refused.
    qa_publisher: bool = False

    def __init__(self, token, permissions, transport, repo_full, bot_login=None):
        super().__init__(token, permissions, transport)
        self.repo = repo_full
        self.base = self.repo_path(repo_full)
        self.bot_login = bot_login

    def __repr__(self):
        return "WriteClient(<redacted>)"

    def write(self, method: str, rel: str, body: dict):
        if not any(m == method and pat.match(rel) for m, pat in self.ALLOWED):
            raise AppAuthError(f"write not allowed: {method} {rel.split('/')[1]}")
        if method == "DELETE" and re.search(r"/labels/(qa%3A|review%3A|cto%3A|needs-aj$)", rel) and not self.qa_publisher:
            raise AppAuthError("only the enabled QA publisher may remove QA's labels")
        if (method == "POST" and re.fullmatch(r"/issues/\d+/labels", rel)
                and any(str(lb).lower().startswith("qa:") for lb in (body.get("labels") or []))
                and not self.qa_publisher):
            # QA's state labels have one writer (R6-F5): the enabled QA publisher.
            raise AppAuthError("only the enabled QA publisher may add QA's labels")
        if rel.endswith("/reviews") and body.get("event") not in ("COMMENT", None):
            raise AppAuthError("agents may not approve or request changes as reviews")
        if method == "PUT":
            pr = self.get(f"{self.base}{rel[:-len('/merge')]}") if self.merge_base else {}
            if (not self.merge_base or (pr.get("base") or {}).get("ref") != self.merge_base
                    or not re.fullmatch(r"[0-9a-f]{40}", str(body.get("sha")))):
                raise AppAuthError("agents may merge only verified heads into staging")
        if method == "PATCH" and rel.startswith("/git/refs/"):
            if (not self.merge_base or set(body) != {"sha", "force"} or body["force"] is not True
                    or not re.fullmatch(r"[0-9a-f]{40}", str(body.get("sha")))):
                raise AppAuthError("agents may only restore an agent branch to a verified commit")
        elif method == "PATCH" and rel.startswith("/issues/comments/"):
            if set(body) != {"body"} or "<!-- quadrahelm-status v1 -->" not in str(body.get("body")):
                raise AppAuthError("agents may only edit Quadrahelm QA's own status comment")
            # Exact author match with the authenticated App's identity: another
            # bot's marked comment is not QA's. No identity: refused.
            if not self.bot_login:
                raise AppAuthError("agents may only edit Quadrahelm QA's own status comment")
            own = self.get(f"{self.base}{rel}")
            if str((own.get("user") or {}).get("login") or "") != self.bot_login or \
                    "<!-- quadrahelm-status v1 -->" not in str(own.get("body") or ""):
                raise AppAuthError("agents may only edit Quadrahelm QA's own status comment")
        elif method == "PATCH" and (set(body) != {"state", "state_reason"}
                                    or body["state"] != "closed"):
            raise AppAuthError("agents may only close an issue as completed")
        if rel.startswith("/statuses/") and (not re.fullmatch(r"Quadrahelm QA \(#[0-9]{1,9}\)", str(body.get("context") or "")) or body.get("state") not in
                                             ("pending", "success", "failure", "error")):
            raise AppAuthError("agents may only set the Quadrahelm QA commit status")
        if rel == "/issues" and (not self.merge_base or body.get("labels") != ["ll-memory"]
                                 or body.get("title") != "Ledger's Lab collective memory"):
            raise AppAuthError("agents may only open the collective-memory issue")
        if rel == "/git/refs" and (not self.merge_base or (
                body.get("ref") != f"refs/heads/{self.merge_base}"
                and not (re.fullmatch(r"refs/heads/agent/issue-\d+", str(body.get("ref")))
                         and re.fullmatch(r"[0-9a-f]{40}", str(body.get("sha")))))):
            # Staging, or a task branch placed at a competition's signed winner.
            raise AppAuthError("agents may only create the staging branch or a task branch")
        headers = {"Authorization": f"token {self._write_token()}",
                   "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ledgerslab-runtime",
                   "Content-Type": "application/json"}
        status, raw = self.transport(method, API + self.base + rel, headers,
                                     json.dumps(body).encode(), 30.0)
        if status >= 400:
            said = " ".join((raw or b"").decode("utf-8", "replace").split())[:160]
            raise AppAuthError(f"GitHub {method} returned HTTP {status}" + (f": {said}" if said else ""),
                               status)
        return json.loads(raw) if raw else {}

    def _write_token(self) -> str:
        """The token writes are sent with. A client may hold a separate,
        narrower token for its writes (ReviewClient does)."""
        return self._token

    def git_auth_header(self) -> str:
        cred = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
        return f"AUTHORIZATION: basic {cred}"

    def secret_values(self) -> list[str]:
        return [self._token, base64.b64encode(f"x-access-token:{self._token}".encode()).decode()]
