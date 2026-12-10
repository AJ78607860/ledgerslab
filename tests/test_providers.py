import json
import logging
import threading

import pytest

from runtime.budget import Budget, BudgetPolicy, BudgetRefused
from runtime.providers import (AnthropicProvider, OpenAIProvider, OpenRouterProvider,
                               ProviderError, Redactor, make_provider)
from runtime.store import Store

KEY = "sk-test-0123456789abcdef"
POLICY = BudgetPolicy(total_usd=1.0, per_provider_daily_usd={
    "openai": 0.5, "anthropic": 0.5, "openrouter": 0.5}, per_task_usd=0.2,
    max_output_tokens=512)


class FakeTransport:
    def __init__(self, status=200, body=None):
        self.calls, self.status, self.body = [], status, body

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, headers, json.loads(body) if body else None))
        return self.status, json.dumps(self.body).encode()


OPENAI_OK = {"choices": [{"message": {"content": "OK"}}],
             "usage": {"prompt_tokens": 20, "completion_tokens": 2}}
ANTHROPIC_OK = {"content": [{"type": "text", "text": "OK"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 20, "output_tokens": 2}}


def budget(**kw):
    return Budget(Store(), kw.pop("policy", POLICY), enabled=kw.pop("enabled", True),
                  env=kw.pop("env", {}), **kw)


@pytest.mark.parametrize("cls,model,body,host,auth", [
    (OpenAIProvider, "gpt-6.2-sol", OPENAI_OK, "api.openai.com", "Authorization"),
    (AnthropicProvider, "claude-opus-5-5", ANTHROPIC_OK, "api.anthropic.com", "x-api-key"),
    (OpenRouterProvider, "google/gemini-3.6-flash", OPENAI_OK, "openrouter.ai", "Authorization"),
])
def test_adapters_send_key_only_to_own_host_and_account_cost(cls, model, body, host, auth):
    t = FakeTransport(body=body)
    b = budget()
    p = cls(model, b, api_key=KEY, transport=t)
    c = p.complete("sys", "Reply with OK", max_tokens=64, task="t1")
    method, url, headers, payload = t.calls[0]
    assert url.startswith(f"https://{host}/") and KEY in headers[auth]
    assert payload["model"] == model
    assert c.text == "OK" and c.input_tokens == 20 and c.output_tokens == 2
    assert c.cost_usd == pytest.approx(b.spent())
    assert c.cost_usd < 0.001
    assert KEY not in repr(p)


def test_anthropic_request_shape():
    t = FakeTransport(body=ANTHROPIC_OK)
    AnthropicProvider("claude-opus-5-5", budget(), api_key=KEY, transport=t).complete(
        "sys", "hi", 64)
    _, _, headers, payload = t.calls[0]
    assert headers["anthropic-version"] == "2026-10-21"
    assert payload["system"] == "sys" and "temperature" not in payload


def test_openrouter_vendor_is_underlying_model_vendor():
    assert OpenRouterProvider("google/gemini-3.6-flash", budget(), api_key=KEY).vendor == "google"
    assert OpenRouterProvider("openai/gpt-x", budget(), api_key=KEY).vendor == "openai"


def test_paid_calls_disabled_by_default():
    b = Budget(Store(), POLICY, env={})
    t = FakeTransport(body=OPENAI_OK)
    with pytest.raises(BudgetRefused):
        OpenAIProvider("gpt-6.2-sol", b, api_key=KEY, transport=t).complete("s", "p", 64)
    assert t.calls == []


def test_zero_budget_by_default_even_when_enabled():
    b = Budget(Store(), BudgetPolicy.from_env({}), enabled=True)
    with pytest.raises(BudgetRefused):
        b.reserve("openai", "gpt-6.2-sol", "p", 64)


def test_unknown_price_or_unset_provider_limit_refused():
    b = budget()
    with pytest.raises(BudgetRefused, match="no price"):
        b.reserve("openai", "mystery-model", "p", 64)
    b2 = budget(policy=BudgetPolicy(1.0, {}, 1.0, 512))
    with pytest.raises(BudgetRefused, match="daily"):
        b2.reserve("openai", "gpt-6.2-sol", "p", 64)


def test_limits_enforced():
    b = budget(policy=BudgetPolicy(0.01, {"anthropic": 1}, 1, 512))
    b.reserve("anthropic", "claude-opus-5-5", "p", 300)   # ~0.006 reserved
    with pytest.raises(BudgetRefused, match="total"):
        b.reserve("anthropic", "claude-opus-5-5", "p", 300)
    b = budget(policy=BudgetPolicy(1, {"anthropic": 1}, 0.007, 512))
    b.reserve("anthropic", "claude-opus-5-5", "p", 300, task="x")
    with pytest.raises(BudgetRefused, match="per-task"):
        b.reserve("anthropic", "claude-opus-5-5", "p", 300, task="x")
    with pytest.raises(BudgetRefused, match="max_output"):
        b.reserve("anthropic", "claude-opus-5-5", "p", 100_000)


def test_concurrent_reservations_cannot_overspend():
    b = budget(policy=BudgetPolicy(0.05, {"anthropic": 1}, 1, 512))
    ok, refused = [], []

    def go():
        try:
            ok.append(b.reserve("anthropic", "claude-opus-5-5", "p", 500))
        except BudgetRefused:
            refused.append(1)
    threads = [threading.Thread(target=go) for _ in range(40)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert b.spent() <= 0.05 and refused


def test_stop_switches_block_paid_calls():
    b = budget()
    b.store.stop("provider:openai")
    with pytest.raises(BudgetRefused, match="stop"):
        b.reserve("openai", "gpt-6.2-sol", "p", 64)
    b.store.resume("provider:openai")
    b.store.stop("global")
    with pytest.raises(BudgetRefused, match="stop"):
        b.reserve("openai", "gpt-6.2-sol", "p", 64)
    b = budget(env={"LEDGERSLAB_STOP": "1"})
    with pytest.raises(BudgetRefused, match="stop"):
        b.reserve("openai", "gpt-6.2-sol", "p", 64)


def test_failed_request_charges_full_reservation_and_hides_key():
    b = budget()
    t = FakeTransport(status=401, body={"error": {"type": "authentication_error",
                                                   "message": f"bad key {KEY}"}})
    with pytest.raises(ProviderError) as exc:
        AnthropicProvider("claude-opus-5-5", b, api_key=KEY, transport=t).complete("s", "p", 64)
    assert KEY not in str(exc.value) and "401" in str(exc.value)
    assert b.spent() > 0


def test_missing_key_never_calls_or_reserves():
    b = budget()
    t = FakeTransport(body=OPENAI_OK)
    with pytest.raises(ProviderError, match="not configured"):
        OpenAIProvider("gpt-6.2-sol", b, api_key="", transport=t).complete("s", "p", 64)
    assert t.calls == [] and b.spent() == 0


def test_anthropic_refusal_is_an_error():
    t = FakeTransport(body={"content": [], "stop_reason": "refusal", "usage": {
        "input_tokens": 5, "output_tokens": 0}})
    with pytest.raises(ProviderError):
        AnthropicProvider("claude-opus-5-5", budget(), api_key=KEY, transport=t).complete(
            "s", "p", 64)


def test_redactor_masks_secrets_in_logs(caplog):
    logger = logging.getLogger("redaction-test")
    logger.addFilter(Redactor([KEY]))
    with caplog.at_level(logging.INFO):
        logger.info("token=%s", KEY)
    assert KEY not in caplog.text and "[REDACTED]" in caplog.text


def test_make_provider_defaults_and_overrides(monkeypatch):
    monkeypatch.setenv("LEDGERSLAB_OPENAI_MODEL", "gpt-5-nano")
    assert make_provider("openai", budget(), api_key=KEY).model == "gpt-5-nano"
    assert make_provider("openrouter", budget(), api_key=KEY).vendor == "google"
    with pytest.raises(ValueError):
        make_provider("unknown", budget())


def test_budget_policy_from_env_rejects_malformed():
    assert BudgetPolicy.from_env({"LEDGERSLAB_BUDGET": "not json"}).total_usd == 0
    p = BudgetPolicy.from_env({"LEDGERSLAB_BUDGET": json.dumps(
        {"total_usd": 2, "per_provider_daily_usd": {"openai": 1}, "per_task_usd": 0.5})})
    assert p.total_usd == 2 and p.per_provider_daily_usd == {"openai": 1}
