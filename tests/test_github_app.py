import base64
import json

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from runtime.github_app import AppAuthError, GitHubApp, app_jwt, verify_readonly
from tests.fake_github import KEY, PEM, TOKEN, FakeGitHub

APP_ID = "987654"


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_jwt_is_valid_rs256_with_short_expiry():
    token = app_jwt(APP_ID, PEM, now=1_000_000)
    header, claims, sig = token.split(".")
    KEY.public_key().verify(_unb64(sig), f"{header}.{claims}".encode(), padding.PKCS1v15(),
                            hashes.SHA256())
    c = json.loads(_unb64(claims))
    assert c["iss"] == APP_ID and c["iat"] == 999_940 and c["exp"] - c["iat"] <= 600


def test_missing_configuration_fails_closed():
    with pytest.raises(AppAuthError, match="App ID"):
        GitHubApp("", PEM)
    with pytest.raises(AppAuthError, match="private key"):
        GitHubApp(APP_ID, "")


def test_verification_succeeds_read_only_and_report_is_safe():
    gh = FakeGitHub()
    report, client = verify_readonly(GitHubApp(APP_ID, PEM, transport=gh), "424242")
    assert report.read_only_verified, report
    assert report.installation_matches_config is True
    assert set(report.token_permission_levels.values()) == {"read"}
    text = json.dumps(report.as_dict())
    for private in (APP_ID, "424242", "synthetic-org", "synthetic-repo", TOKEN):
        assert private not in text
    assert TOKEN not in repr(client)
    methods = {m for m, p, _ in gh.calls if not p.startswith("/app")}
    assert methods == {"GET"}


def test_token_request_downgrades_write_permissions_to_read():
    gh = FakeGitHub(installs=[{"id": 1, "permissions": {
        "contents": "write", "pull_requests": "write", "administration": "write",
        "metadata": "read"}}])
    report, _ = verify_readonly(GitHubApp(APP_ID, PEM, transport=gh))
    assert report.read_only_verified
    assert report.installation_write_permissions == ["administration", "contents",
                                                     "pull_requests"]
    assert "administration" not in report.token_permission_levels


def test_token_with_write_permission_is_rejected():
    gh = FakeGitHub(token_perms={"contents": "write", "metadata": "read"})
    report, client = verify_readonly(GitHubApp(APP_ID, PEM, transport=gh))
    assert not report.read_only_verified and client is None
    assert "write" in report.error


def test_installation_id_mismatch_fails():
    report, _ = verify_readonly(GitHubApp(APP_ID, PEM, transport=FakeGitHub()), "1")
    assert report.installation_matches_config is False and not report.read_only_verified


def test_multiple_installations_require_explicit_id():
    gh = FakeGitHub(installs=[{"id": 1, "permissions": {"metadata": "read"}},
                              {"id": 2, "permissions": {"metadata": "read"}}])
    report, _ = verify_readonly(GitHubApp(APP_ID, PEM, transport=gh))
    assert not report.read_only_verified and "CALIBER_INSTALLATION_ID" in report.error


def test_configured_repository_must_be_visible():
    gh = FakeGitHub()
    report, _ = verify_readonly(GitHubApp(APP_ID, PEM, transport=gh), None, "other/repo")
    assert report.target_repository_visible is False and not report.read_only_verified
    report, _ = verify_readonly(GitHubApp(APP_ID, PEM, transport=gh), None,
                                "Synthetic-Org/Synthetic-Repo")
    assert report.read_only_verified


def test_http_errors_reported_without_detail():
    def denied(method, url, headers, body, timeout):
        return 401, b'{"message": "Bad credentials"}'
    report, _ = verify_readonly(GitHubApp(APP_ID, PEM, transport=denied))
    assert not report.app_authenticated and "401" in report.error
