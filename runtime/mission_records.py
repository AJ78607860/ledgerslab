"""Signed mission records: how an approved Quadrahelm mission reaches the runner.

The operator presses Go in Quadrahelm (the Tower). The Tower posts one signed
record to the locked missions issue in the Ledger's Lab repository. The runner
(``.github/workflows/missions.yml``) reads only comments by trusted numeric
user ids whose HMAC verifies with the administrator control key, the same
trust model as the control records (``control.py``): the agents' App can
comment, but cannot forge a record.

A record names the exact work the operator approved: the installation, the
one repository, its base branch and required checks, the weekly budget, and
each task's issue number with the SHA-256 digest of its text at approval
time. If the issue's text changes afterwards, the runner refuses it.

A later "stopped" record for the same mission stops it.

The missions issue may live in a public repository, so a record's contents
(the customer's repository, branch, checks, issues and budget) are encrypted
with a key derived from the control key (AES-GCM); the comment's visible title
names only the mission id. The HMAC covers the plaintext, as before.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time

MARKER = re.compile(r"<!-- ledgerslab-mission (\{.*?\}) -->", re.S)
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,100}")
DIGEST = re.compile(r"[a-f0-9]{64}")
MISSION_ID = re.compile(r"[a-f0-9]{16}")
MAX_TASKS = 20
MAX_PAGES = 10


class RecordError(ValueError):
    """A mission record that is malformed or not trusted."""


def missions_repository(env=os.environ) -> str:
    """Where mission records live: one setting for the Tower that posts them
    and the runner that reads them."""
    return (env.get("LEDGERSLAB_CONTROL_REPOSITORY") or env.get("LEDGERSLAB_REPOSITORY") or "").strip()


def _cipher(key: bytes):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    derived = HKDF(hashes.SHA256(), 32, salt=None, info=b"ll-mission-enc-v1").derive(key)
    return AESGCM(derived)


def seal(plain: bytes, key: bytes) -> str:
    nonce = os.urandom(12)
    return base64.urlsafe_b64encode(nonce + _cipher(key).encrypt(nonce, plain, b"ll-mission-v1")).decode()


def unseal(sealed: str, key: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    try:
        raw = base64.urlsafe_b64decode(sealed.encode())
        return _cipher(key).decrypt(raw[:12], raw[12:], b"ll-mission-v1")
    except (InvalidTag, ValueError, TypeError):
        raise RecordError("mission record does not decrypt") from None


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def sign(payload: dict, key: bytes) -> str:
    if len(key) < 32:
        raise RecordError("mission records need the administrator control key")
    return hmac.new(key, b"ll-mission-v1\n" + _canonical(payload), hashlib.sha256).hexdigest()


def validate(payload: dict) -> dict:
    """Every field checked; nothing defaulted."""
    try:
        kind = payload["kind"]
        mission = str(payload["mission"])
        if kind not in ("approved", "stopped") or not MISSION_ID.fullmatch(mission):
            raise RecordError("unknown mission record")
        out = {"kind": kind, "mission": mission, "issued_at": float(payload["issued_at"]),
               "actor": str(payload["actor"])[:80]}
        if kind == "stopped":
            return out
        repo = str(payload["repository"]).lower()
        branch = str(payload["base_branch"])
        checks = sorted({str(c)[:100] for c in payload["checks"]})
        usd = float(payload["weekly_usd"])
        tasks = payload["tasks"]
        if (not REPO.fullmatch(repo) or not BRANCH.fullmatch(branch) or ".." in branch
                or not checks or not 0 < usd <= 1000 or not isinstance(tasks, list)
                or not 1 <= len(tasks) <= MAX_TASKS):
            raise RecordError("mission record out of range")
        clean = []
        for t in tasks:
            issue, digest, author = int(t["issue"]), str(t["digest"]), int(t["author_id"])
            cap = float(t["cap_usd"])     # the per-task cap the operator saw at Go
            if issue <= 0 or author <= 0 or not DIGEST.fullmatch(digest) or not 0 < cap <= usd:
                raise RecordError("mission task out of range")
            clean.append({"issue": issue, "digest": digest, "author_id": author,
                          "cap_usd": round(cap, 2)})
        test = payload.get("test_command")
        if test is not None and (not isinstance(test, str) or len(test) > 300 or "\n" in test):
            raise RecordError("test command out of range")
        out.update({"installation": int(payload["installation"]), "repository": repo,
                    "base_branch": branch, "checks": checks, "weekly_usd": round(usd, 2),
                    "tasks": clean, "test_command": test})
        if out["installation"] <= 0:
            raise RecordError("installation out of range")
        return out
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, RecordError):
            raise
        raise RecordError("malformed mission record") from None


def comment(payload: dict, key: bytes, issued_at: float | None = None) -> str:
    payload = dict(payload, issued_at=round(time.time() if issued_at is None else issued_at, 6))
    clean = validate(payload)
    record = {"enc": seal(_canonical(clean), key), "sig": sign(clean, key)}
    # Only the mission id is visible: no customer repository, branch or issue.
    title = f"Mission {clean['mission']} {clean['kind']}"
    return f"{title}\n\n<!-- ledgerslab-mission {json.dumps(record, sort_keys=True)} -->"


def read(comments, key: bytes, trusted: set[int]) -> dict[str, dict]:
    """Verified records by mission: the approval, and ``stopped`` when a stop
    record follows it. Untrusted authors and bad signatures are ignored."""
    approved, stopped = {}, set()
    for c in comments:
        if (c.get("user") or {}).get("id") not in trusted:
            continue
        for m in MARKER.finditer(c.get("body") or ""):
            try:
                rec = json.loads(m.group(1))
                payload = validate(json.loads(unseal(str(rec["enc"]), key)))
            except (ValueError, KeyError, TypeError):
                continue
            if not hmac.compare_digest(str(rec.get("sig", "")), sign(payload, key)):
                continue
            if payload["kind"] == "stopped":
                stopped.add(payload["mission"])
            elif payload["mission"] not in approved:
                approved[payload["mission"]] = payload   # the first approval stands
    out = {}
    for mid, rec in approved.items():
        out[mid] = dict(rec, stopped=mid in stopped)
    return out


def fetch(reader, repository: str, issue: int, key: bytes, trusted: set[int]) -> dict[str, dict]:
    """All verified records from the locked missions issue. Fails closed."""
    meta = reader.get(f"/repos/{repository}/issues/{issue}") or {}
    if meta.get("locked") is not True:
        raise RecordError("the missions issue must be locked to collaborators")
    comments, page = [], 1
    while True:
        if page > MAX_PAGES:
            raise RecordError("the missions issue has too many comments; start a new locked one")
        batch = reader.get(f"/repos/{repository}/issues/{issue}/comments?per_page=100&page={page}") or []
        comments.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return read(comments, key, trusted)


def ineligible(issue: dict) -> str | None:
    """Why the runner would refuse this issue (``handover.approved_issue`` and
    the hold labels), checked at Go and before each run; None if eligible."""
    from .caliber import BLOCKED_LABELS
    from .handover import AUTHORS
    user = issue.get("user") or {}
    labels = {(l or {}).get("name") for l in issue.get("labels") or [] if isinstance(l, dict)}
    if "pull_request" in issue:
        return "a pull request (reviews of existing pull requests aren't run by missions yet)"
    if issue.get("state") != "open":
        return "not open"
    if issue.get("number") == 8:
        return "issue #8 is reserved"
    if user.get("type") != "User":
        return "opened by a bot"
    if issue.get("author_association") not in AUTHORS:
        return "opened by someone outside the repository's owners, members and collaborators"
    if len(issue.get("body") or "") > 8000:
        return "description longer than 8,000 characters"
    if labels & (BLOCKED_LABELS | {"team:stop"}):
        return "on hold (" + ", ".join(sorted(labels & (BLOCKED_LABELS | {"team:stop"}))) + ")"
    return None


class MissionPublisher:
    """Posts mission records with the Tower's administrator token."""

    def __init__(self, transport, repository: str, issue: int, key: bytes, token: str):
        if len(key) < 32 or not token or not REPO.fullmatch(repository):
            raise RecordError("mission publishing is not configured")
        self.transport, self.repository, self.issue = transport, repository, int(issue)
        self._key, self._token = key, token

    def __repr__(self):
        return "MissionPublisher(<redacted>)"

    def publish(self, payload: dict) -> None:
        body = json.dumps({"body": comment(payload, self._key)}).encode()
        status, _ = self.transport(
            "POST", f"https://api.github.com/repos/{self.repository}/issues/{self.issue}/comments",
            {"Authorization": f"Bearer {self._token}", "Accept": "application/vnd.github+json",
             "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "ledgerslab-missions",
             "Content-Type": "application/json"}, body, 30.0)
        if status >= 300:
            raise RuntimeError(f"GitHub returned HTTP {status}")


def publisher_from_env(env, transport):
    """None unless every part is configured: then Go only queues."""
    issue = env.get("LEDGERSLAB_MISSIONS_ISSUE")
    key = env.get("LEDGERSLAB_CONTROL_KEY", "")
    token = env.get("LEDGERSLAB_CONTROL_PUBLISH_TOKEN", "")
    repo = missions_repository(env)
    if not (issue and issue.isdigit() and len(key) >= 32 and token and REPO.fullmatch(repo)):
        return None
    return MissionPublisher(transport, repo, int(issue), key.encode(), token)
