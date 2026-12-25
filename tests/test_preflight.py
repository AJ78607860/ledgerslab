"""The preflight command: every configuration problem in one pass, none raised.

Each of the four trips that activated the Caliber pilot one failure per run
(25 Dec 2026) must be named by ONE preflight pass over the same environment.
"""
import json

import pytest

from runtime import preflight, qa_repos
from runtime.github_app import AppAuthError


GOOD = {
    "LEDGERSLAB": json.dumps({"on": True, "trusted_ids": [1], "weekly_usd": 300,
                              "agents_weekly_usd": 250}),
    "LEDGERSLAB_QA_PROVIDER": "ajllm",
    "LEDGERSLAB_QA_REPOS": "Caliber-AI-Work/Caliber:ledger/core:test (postgres)",
    "LEDGERSLAB_QA_APP_ID": "6390432",
    "LEDGERSLAB_QA_APP_PRIVATE_KEY": "pem",
    "LEDGERSLAB_QA_INSTALLATION_ID": "197303327",
    "AJ_LLM_LAYER_URL": "https://layer.example",
    "AJ_LLM_LAYER_KEY": "layer-key",
    "LEDGERSLAB_PILOT_OPENROUTER_KEY": "sk-or-v1-abcd1234efgh5678",
    "LEDGERSLAB_PILOT_KEY_LABEL": "AJ-Finance 2",
    "LEDGERSLAB_REPOSITORY": "LedgersLabAI/ledgerslab",
}

KEY_META = {"label": "AJ-Finance 2", "limit": 250, "limit_remaining": 110,
            "usage_weekly": 140, "byok_usage_weekly": 0,
            "include_byok_in_limit": True, "limit_reset": "weekly"}


class Installed:
    """A review App whose installation matches the configuration exactly."""

    def __init__(self, perms=None, selection="selected"):
        self.perms = perms or {"metadata": "read", "contents": "read", "pull_requests": "write",
                               "issues": "write", "checks": "read"}
        self.selection = selection

    def installation(self):
        return {"id": 5, "repository_selection": self.selection, "permissions": self.perms}

    def installation_repositories(self, installation):
        return [{"full_name": "Caliber-AI-Work/Caliber"}]


def transport_for(key_meta, layer_status=200):
    def transport(method, url, headers, body, timeout):
        if "openrouter.ai/api/v1/key" in url:
            return 200, json.dumps({"data": key_meta}).encode()
        if "layer.example" in url:
            return layer_status, b"ok"
        raise AssertionError(f"unexpected request {url}")
    return transport


@pytest.fixture
def wired(monkeypatch):
    from runtime import pilot_spend
    monkeypatch.setattr(pilot_spend, "urllib_transport", transport_for(dict(KEY_META)))
    app = Installed()
    monkeypatch.setattr(qa_repos, "review_app", lambda env: (app, app.installation()))
    return app


def test_a_correct_environment_has_no_problems(wired):
    assert preflight.problems(dict(GOOD)) == []


def test_every_trip_of_25_december_is_named_in_one_pass(monkeypatch):
    """The four failures that each cost one run are all in one list."""
    from runtime import pilot_spend
    meta = dict(KEY_META, include_byok_in_limit=False)        # trip 4: the key flag
    monkeypatch.setattr(pilot_spend, "urllib_transport", transport_for(meta, layer_status=503))

    def refused(env):
        raise AppAuthError("GitHub POST app returned HTTP 404")
    monkeypatch.setattr(qa_repos, "review_app", refused)
    env = dict(GOOD)
    env["LEDGERSLAB"] = json.dumps({"on": True, "trusted_ids": [1]})   # trips 1+3: no budget, no share
    found = preflight.problems(env)
    text = "\n".join(found)
    assert "weekly_usd is not stated" in text
    assert "agents_weekly_usd" in text
    assert "BYOK" in text
    assert "the Layer looks down or suspended" in text                 # trip 2: suspended Layer
    assert "qa-app" in text and "404" in text
    assert len(found) >= 5


def test_problems_are_collected_not_raised(monkeypatch):
    env = dict(GOOD, LEDGERSLAB="{not json")
    from runtime import pilot_spend
    monkeypatch.setattr(pilot_spend, "urllib_transport", transport_for(dict(KEY_META)))
    app = Installed()
    monkeypatch.setattr(qa_repos, "review_app", lambda e: (app, app.installation()))
    found = preflight.problems(env)
    assert any("LEDGERSLAB is not valid JSON" in p for p in found)


def test_key_and_label_must_match(monkeypatch):
    from runtime import pilot_spend
    monkeypatch.setattr(pilot_spend, "urllib_transport",
                        transport_for(dict(KEY_META, label="Other", name="Other")))
    app = Installed()
    monkeypatch.setattr(qa_repos, "review_app", lambda e: (app, app.installation()))
    found = preflight.problems(dict(GOOD))
    assert any("does not match LEDGERSLAB_PILOT_KEY_LABEL" in p for p in found)


def test_a_limit_above_the_share_is_named(monkeypatch):
    from runtime import pilot_spend
    monkeypatch.setattr(pilot_spend, "urllib_transport",
                        transport_for(dict(KEY_META, limit=300, limit_remaining=160)))
    app = Installed()
    monkeypatch.setattr(qa_repos, "review_app", lambda e: (app, app.installation()))
    found = preflight.problems(dict(GOOD))
    assert any("limit is above agents_weekly_usd" in p for p in found)


def test_wrong_app_permissions_are_named(monkeypatch):
    from runtime import pilot_spend
    monkeypatch.setattr(pilot_spend, "urllib_transport", transport_for(dict(KEY_META)))
    app = Installed(perms={"metadata": "read", "contents": "write", "pull_requests": "write",
                           "issues": "write", "checks": "read"})
    monkeypatch.setattr(qa_repos, "review_app", lambda e: (app, app.installation()))
    found = preflight.problems(dict(GOOD))
    assert any("read and comment" in p for p in found)


def test_an_empty_environment_is_quiet():
    """Nothing configured, nothing to run, nothing to report."""
    assert preflight.problems({}) == []


def test_a_network_failure_on_the_key_check_is_listed_and_does_not_end_the_pass(wired, monkeypatch):
    from runtime import pilot_spend

    def offline(method, url, *_):
        raise OSError("network unreachable")
    monkeypatch.setattr(pilot_spend, "urllib_transport", offline)
    found = preflight.problems(dict(GOOD))
    assert any(f.startswith("openrouter: OSError") for f in found)
    assert any(f.startswith("layer: OSError") for f in found)      # the later checks still ran
