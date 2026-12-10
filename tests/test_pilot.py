import json

from runtime.budget import Budget, BudgetPolicy
from runtime.github_app import GitHubApp, verify_readonly
from runtime.peers import parse_verdict
from runtime.pilot import backlog_metrics, review_pilot
from runtime.providers import AnthropicProvider, OpenAIProvider, OpenRouterProvider
from runtime.store import MERGE_READY, PASS, REJECT, REVIEW1, Store
from runtime.__main__ import main
from tests.fake_github import PEM, FakeGitHub, pr

NOW = 1_765_324_800.0  # 2025-12-10T00:00:00Z
REPO = "synthetic-org/synthetic-repo"


def client_for(gh):
    report, client = verify_readonly(GitHubApp("1", PEM, transport=gh))
    assert report.read_only_verified
    return client


def test_backlog_metrics_are_aggregate_only():
    gh = FakeGitHub(prs=[pr(1, "a" * 40, created="2025-11-30T00:00:00Z"),
                         pr(2, "b" * 40, created="2025-12-09T00:00:00Z", draft=True)],
                    reviews={1: [{"state": "APPROVED", "submitted_at": "2025-12-01T00:00:00Z"}]},
                    checks={"a" * 40: [{"name": "t", "status": "completed",
                                         "conclusion": "success"}]})
    m = backlog_metrics(client_for(gh), REPO, now=NOW)
    assert m["open_prs"] == 2 and m["draft_prs"] == 1
    assert m["approved"] == 1 and m["unreviewed"] == 1
    assert m["ci_green"] == 1 and m["ci_pending_or_missing"] == 1
    assert m["first_review_delay_days_median"] == 1.0
    assert all(isinstance(v, (int, float)) or v is None for v in m.values())


class ModelDouble:
    """Fake provider transport answering with a fixed verdict."""

    def __init__(self, verdict, openai_style):
        self.verdict, self.openai_style, self.prompts = verdict, openai_style, []

    def __call__(self, method, url, headers, body, timeout):
        payload = json.loads(body)
        self.prompts.append(payload)
        text = json.dumps({"verdict": self.verdict, "summary": "synthetic"})
        if self.openai_style:
            data = {"choices": [{"message": {"content": text}}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20}}
        else:
            data = {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 20}}
        return 200, json.dumps(data).encode()


def providers(budget, verdicts=("pass", "pass", "pass")):
    doubles = [ModelDouble(verdicts[0], True), ModelDouble(verdicts[1], False),
               ModelDouble(verdicts[2], True)]
    return [OpenAIProvider("gpt-6.2-sol", budget, api_key="k" * 20, transport=doubles[0]),
            AnthropicProvider("claude-opus-5-5", budget, api_key="k" * 20, transport=doubles[1]),
            OpenRouterProvider("google/gemini-3.6-flash", budget, api_key="k" * 20,
                               transport=doubles[2])], doubles


POLICY = BudgetPolicy(1.0, {"openai": 0.3, "anthropic": 0.3, "openrouter": 0.3}, 0.2, 512)


def test_review_pilot_end_to_end_with_mocks():
    sha = "c" * 40
    gh = FakeGitHub(prs=[pr(7, sha)], checks={sha: [{"name": "t", "status": "completed",
                                                    "conclusion": "success"}]})
    store = Store()
    budget = Budget(store, POLICY, enabled=True, env={})
    provs, doubles = providers(budget)
    out = review_pilot(client_for(gh), REPO, provs, budget, store, max_prs=1)
    assert out["stage_counts"] == {MERGE_READY: 1}
    assert out["completed_stages"] == 2  # review:1 and review:2 by two vendors
    assert 0 < out["estimated_usd"] <= 1.0
    vendors = [v for _, v, _ in store.touches("pr#7")]
    assert len(set(vendors)) == 2
    # Diff reaches the model wrapped as untrusted data; nothing is written back.
    sent = [p for d in doubles for p in d.prompts]
    assert any("<diff>" in json.dumps(p) for p in sent)
    assert {m for m, path, _ in gh.calls if not path.startswith("/app")} == {"GET"}


def test_review_pilot_rejection_and_budget_refusal():
    sha = "d" * 40
    gh = FakeGitHub(prs=[pr(8, sha)])
    store = Store()
    budget = Budget(store, POLICY, enabled=True, env={})
    provs, _ = providers(budget, verdicts=("reject", "reject", "reject"))
    out = review_pilot(client_for(gh), REPO, provs, budget, store, max_prs=1)
    assert out["stage_counts"] == {REVIEW1: 1}
    assert out["blocked_needing_human"] == 1

    store2 = Store()
    off = Budget(store2, POLICY, enabled=False, env={})
    provs, doubles = providers(off)
    out = review_pilot(client_for(FakeGitHub(prs=[pr(9, sha)])), REPO, provs, off, store2,
                       max_prs=1)
    assert out["estimated_usd"] == 0 and all(not d.prompts for d in doubles)
    assert out["errors"] >= 1


def test_parse_verdict_is_strict():
    assert parse_verdict('{"verdict": "pass", "summary": "ok"}')[0] == PASS
    assert parse_verdict("looks good to me")[0] == REJECT
    assert parse_verdict('{"verdict": "PASS"}')[0] == PASS
    assert parse_verdict('{"verdict": "approve"}')[0] == REJECT


def test_cli_verify_without_configuration_fails_closed(monkeypatch, capsys):
    for k in ("CALIBER_APP_ID", "CALIBER_APP_PRIVATE_KEY"):
        monkeypatch.delenv(k, raising=False)
    assert main(["--state", ":memory:", "verify-caliber"]) == 2
    assert json.loads(capsys.readouterr().out)["read_only_verified"] is False


def test_cli_smoke_refuses_without_approval(monkeypatch, capsys):
    monkeypatch.delenv("LEDGERSLAB_PAID_CALLS", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-not-a-real-key-000000")
    assert main(["--state", ":memory:", "smoke", "--providers", "openai"]) == 2
    out = capsys.readouterr().out
    assert "paid calls disabled" in out and "sk-not-a-real-key" not in out


def test_cli_stop_switch(monkeypatch, capsys, tmp_path):
    state = str(tmp_path / "s.db")
    assert main(["--state", state, "stop", "--reason", "test"]) == 0
    assert Store(state).stopped()
    monkeypatch.setenv("LEDGERSLAB_STOP", "1")
    assert main(["--state", state, "smoke"]) == 3


def test_cli_smoke_refuses_openrouter_without_hard_limit(monkeypatch, capsys):
    import runtime.providers as prov
    monkeypatch.setenv("LEDGERSLAB_PAID_CALLS", "enabled")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-000000000000")
    calls = []

    def fake(method, url, headers, body, timeout):
        calls.append((method, url))
        if url.endswith("/api/v1/key"):
            return 200, json.dumps({"data": {"limit": None, "budgets": []}}).encode()
        return 200, json.dumps({"choices": [{"message": {"content": "OK"}}],
                                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}).encode()
    monkeypatch.setattr(prov, "urllib_transport", fake)
    monkeypatch.setattr(prov.Provider.__init__, "__defaults__",
                        (None, fake, 120.0))
    assert main(["--state", ":memory:", "smoke", "--providers", "openrouter"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["provider_limits"]["openrouter"]["hard_limit_set"] is False
    assert out["results"]["openrouter"]["error"] == "stop switch active"
    assert all(u.endswith("/api/v1/key") for _, u in calls)


def test_cli_usage_report(capsys):
    assert main(["--state", ":memory:", "usage"]) == 0
    assert json.loads(capsys.readouterr().out)["total_calls"] == 0
