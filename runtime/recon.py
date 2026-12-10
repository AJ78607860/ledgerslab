"""Read-only reconnaissance of the target repository's toolchain and rules.

Output is limited to booleans, counts and language names so it is safe for
public workflow logs. No file contents, paths beyond a fixed list, names or
identifiers are reported.
"""
from __future__ import annotations

from .github_app import AppAuthError, InstallationClient

MARKERS = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", ".github/CODEOWNERS",
           ".github/pull_request_template.md", "pyproject.toml", "requirements.txt",
           "setup.cfg", "pytest.ini", "tox.ini", "package.json", "package-lock.json",
           "pnpm-lock.yaml", "yarn.lock", "go.mod", "Cargo.toml", "Makefile",
           "Dockerfile", "docker-compose.yml", ".nvmrc", ".python-version",
           "poetry.lock", "uv.lock")


def _exists(client: InstallationClient, base: str, path: str) -> bool:
    try:
        client.get(f"{base}/contents/{path}")
        return True
    except AppAuthError:
        return False


def recon(client: InstallationClient, repo: str) -> dict:
    base = client.repo_path(repo)
    info = client.get(base)
    langs = client.get(f"{base}/languages") or {}
    total = sum(langs.values()) or 1
    branch = client.get(f"{base}/branches/{info['default_branch']}")
    try:
        workflows = client.get(f"{base}/contents/.github/workflows")
        n_workflows = sum(1 for f in workflows if f.get("name", "").endswith((".yml", ".yaml")))
    except AppAuthError:
        n_workflows = 0
    ready = client.get(f"{base}/issues?labels=ready&state=open&per_page=100") or []
    return {
        "languages_pct": {k: round(100 * v / total) for k, v in
                          sorted(langs.items(), key=lambda kv: -kv[1])[:6]},
        "size_mb": round(info.get("size", 0) / 1024, 1),
        "default_branch_protected": bool(branch.get("protected")),
        "workflow_files": n_workflows,
        "files_present": {m: _exists(client, base, m) for m in MARKERS},
        "open_issues_labelled_ready": sum(1 for i in ready if "pull_request" not in i),
        "allow_squash_merge": info.get("allow_squash_merge"),
        "delete_branch_on_merge": info.get("delete_branch_on_merge"),
    }
