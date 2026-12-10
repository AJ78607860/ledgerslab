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
               "actions")


class AppAuthError(Exception):
    pass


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

    def readonly_token(self, installation: dict) -> "InstallationClient":
        """Mint an installation token restricted to read permissions."""
        granted = installation.get("permissions") or {}
        wanted = {k: "read" for k in READ_SCOPES if k in granted}
        if not wanted:
            raise AppAuthError("installation grants no readable permissions")
        resp = self._call("POST", f"/app/installations/{int(installation['id'])}/access_tokens",
                          self._jwt(), body={"permissions": wanted})
        perms = resp.get("permissions") or {}
        writable = sorted(k for k, v in perms.items() if v not in READ_LEVELS)
        if writable:
            raise AppAuthError("token carries write permissions: " + ", ".join(writable))
        return InstallationClient(resp["token"], perms, self.transport)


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
            raise AppAuthError(f"GitHub GET returned HTTP {status}")
        return json.loads(raw) if raw else None

    def get_text(self, path: str, accept: str) -> str:
        headers = {"Authorization": f"token {self._token}", "Accept": accept,
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ledgerslab-runtime"}
        status, raw = self.transport("GET", API + path, headers, None, 30.0)
        if status >= 400:
            raise AppAuthError(f"GitHub GET returned HTTP {status}")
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
