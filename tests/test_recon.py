import json

from runtime.github_app import GitHubApp, verify_readonly
from runtime.recon import recon
from tests.fake_github import PEM, FakeGitHub


def test_recon_reports_only_safe_metadata():
    gh = FakeGitHub(issues=[{"number": 3, "title": "secret title"}, {"number": 4,
                                                                     "pull_request": {}}])
    _, client = verify_readonly(GitHubApp("1", PEM, transport=gh))
    r = recon(client, "synthetic-org/synthetic-repo")
    assert r["languages_pct"] == {"Python": 90, "TypeScript": 10}
    assert r["files_present"]["AGENTS.md"] and not r["files_present"]["package.json"]
    assert r["default_branch_protected"] and r["workflow_files"] == 1
    assert r["open_issues_labelled_ready"] == 1
    text = json.dumps(r)
    assert "secret title" not in text and "synthetic" not in text
    assert {m for m, p, _ in gh.calls if not p.startswith("/app")} == {"GET"}
