"""In-memory GitHub API double with synthetic data only."""
import json
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()
TOKEN = "ghs_syntheticinstallationtoken000"


class FakeGitHub:
    def __init__(self, installs=None, token_perms=None, repos=("synthetic-org/synthetic-repo",),
                 prs=(), reviews=None, checks=None, diff="+print('hello')\n",
                 files=("AGENTS.md", "pyproject.toml"), issues=()):
        self.installs = installs if installs is not None else [
            {"id": 424242, "permissions": {"metadata": "read", "contents": "read",
                                           "pull_requests": "read", "checks": "read"}}]
        self.token_perms = token_perms
        self.repos = list(repos)
        self.prs = list(prs)
        self.reviews = reviews or {}
        self.checks = checks or {}
        self.diff = diff
        self.files = set(files)
        self.issues = list(issues)
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        path = urlsplit(url).path
        self.calls.append((method, path, headers.get("Authorization", "")))
        auth = headers.get("Authorization", "")
        if path == "/app" or path == "/app/installations":
            assert auth.startswith("Bearer ")
            return 200, json.dumps({"slug": "x"} if path == "/app" else self.installs).encode()
        if method == "POST" and path.endswith("/access_tokens"):
            requested = json.loads(body)["permissions"]
            perms = self.token_perms if self.token_perms is not None else requested
            return 201, json.dumps({"token": TOKEN, "permissions": perms}).encode()
        assert method == "GET", "read-only client must never write"
        assert auth == f"token {TOKEN}"
        if path == "/installation/repositories":
            return 200, json.dumps({"repositories": [{"full_name": r} for r in self.repos]}).encode()
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == "repos":
            return 200, json.dumps({"full_name": f"{parts[2]}/{parts[3]}",
                                    "default_branch": "main", "size": 2048,
                                    "allow_squash_merge": True}).encode()
        if "/git/trees/" in path:
            return 200, json.dumps({"truncated": False, "tree": [
                {"path": p, "type": "blob"} for p in sorted(self.files)
                + ["app/tests/test_ledger.py", "docs/ENGINEERING_RULES.md"]]}).encode()
        if path.endswith("/languages"):
            return 200, json.dumps({"Python": 900, "TypeScript": 100}).encode()
        if "/branches/" in path:
            return 200, json.dumps({"name": "main", "protected": True}).encode()
        if "/contents/" in path:
            rel = path.split("/contents/", 1)[1]
            if rel == ".github/workflows":
                return 200, json.dumps([{"name": "ci.yml"}]).encode()
            if rel in self.files:
                return 200, json.dumps({"path": rel}).encode()
            return 404, b"{}"
        if path.endswith("/issues"):
            return 200, json.dumps(self.issues).encode()
        if path.endswith("/pulls"):
            return 200, json.dumps(self.prs).encode()
        if "/pulls/" in path and path.endswith("/reviews"):
            return 200, json.dumps(self.reviews.get(int(parts[-2]), [])).encode()
        if "/pulls/" in path:
            return 200, self.diff.encode()
        if path.endswith("/check-runs"):
            sha = parts[-2]
            return 200, json.dumps({"check_runs": self.checks.get(sha, [])}).encode()
        return 404, b"{}"


def pr(n, sha, created="2026-11-01T00:00:00Z", updated="2026-12-01T00:00:00Z", draft=False):
    return {"number": n, "head": {"sha": sha}, "created_at": created, "updated_at": updated,
            "draft": draft, "body": "", "labels": []}


def red_team_turn(body: str):
    """A red team that writes one passing attack test and reports it held.
    Stateless: the first turn has no RESULT yet. None when not the red team."""
    if "You are the red team" not in body:
        return None
    if "RESULT:" not in body:
        return {"action": "write", "path": "tests/redteam/test_probe.py",
                "content": "def test_probe():\n    assert True\n"}
    return {"action": "verdict", "verdict": "held", "summary": "Could not break it"}


def reply(vendor: str, openai_style: bool, action: dict):
    """A provider HTTP response carrying one agent action."""
    import json
    text = json.dumps(action)
    data = {"model": vendor + "/test-model"}
    if openai_style:
        data.update(choices=[{"message": {"content": text}}],
                    usage={"prompt_tokens": 100, "completion_tokens": 30})
    else:
        data.update(content=[{"type": "text", "text": text}],
                    usage={"input_tokens": 100, "output_tokens": 30})
    return 200, json.dumps(data).encode()
