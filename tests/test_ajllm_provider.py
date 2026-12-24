"""Quadrahelm on AJ's own LLM Layer: the Layer picks the model, Ledger's Lab's spend controls still apply."""
import json

import pytest

from runtime.budget import Budget, BudgetPolicy, BudgetRefused
from runtime.jarvis_commands import Assistant
from runtime.providers import AJLayerProvider, ProviderError
from runtime.store import Store

KEY = "ajllm-app-key-0123456789abcdef0123456789"
URL = "https://aj-llm-layer-prod.onrender.com"
LAYER_OK = {"text": "Hello AJ.", "provider": "anthropic", "model": "claude-haiku-5-5",
            "usage": {"input_tokens": 120, "output_tokens": 8}, "cost_usd": 0.000016,
            "call_id": "c1", "selection": "untested", "fallback_used": False}


class FakeTransport:
    def __init__(self, status=200, body=None):
        self.calls, self.status, self.body = [], status, body if body is not None else LAYER_OK

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, headers, json.loads(body) if body else None, timeout))
        return self.status, json.dumps(self.body).encode()


def budget(policy=None):
    return Budget(Store(), policy or BudgetPolicy(total_usd=1.0, per_task_usd=0.2,
                                                  max_output_tokens=1024),
                  enabled=True, env={})


def layer(transport, url=URL, **kw):
    return AJLayerProvider(url, kw.pop("budget", None) or budget(), api_key=KEY,
                           transport=transport, timeout=45.0, **kw)


def test_calls_the_layer_with_only_its_app_key():
    t = FakeTransport()
    done = layer(t).complete("You are Quadrahelm.", "hi", max_tokens=200)
    method, url, headers, body, timeout = t.calls[0]
    assert (method, url) == ("POST", URL + "/v1/complete")
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert body["tier"] == "standard" and body["data_class"] == "personal"
    assert body["system"] == "You are Quadrahelm." and body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["max_tokens"] == 200 and body["purpose"] == "quadrahelm"
    assert done.text == "Hello AJ." and done.model == "claude-haiku-5-5" and done.vendor == "anthropic"


def test_records_the_cost_the_layer_reports():
    b = budget()
    done = layer(FakeTransport(), budget=b).complete("s", "hi")
    assert done.cost_usd == pytest.approx(0.000016)
    assert b.spent() == pytest.approx(0.000016)


def test_unknown_cost_is_priced_from_tokens_at_the_ceiling_not_zero():
    body = dict(LAYER_OK, cost_usd=None)
    done = layer(FakeTransport(body=body)).complete("s", "hi")
    assert done.cost_usd == pytest.approx((120 * 24.0 + 8 * 120.0) / 1e6)


def test_spend_controls_still_apply():
    b = Budget(Store(), BudgetPolicy(total_usd=1.0), enabled=False, env={})
    t = FakeTransport()
    with pytest.raises(BudgetRefused):
        layer(t, budget=b).complete("s", "hi")
    assert t.calls == []


def test_layer_errors_do_not_leak_the_key():
    t = FakeTransport(status=429, body={"error": "quota", "attempts": []})
    with pytest.raises(ProviderError) as e:
        layer(t).complete("s", "hi")
    assert "429" in str(e.value) and "quota" in str(e.value) and KEY not in str(e.value)


@pytest.mark.parametrize("url", ["http://aj-llm-layer-prod.onrender.com", "ftp://x.example",
                                 "https://", "https://evil.example?x=https://ok", "not a url"])
def test_only_https_layer_addresses(url):
    with pytest.raises(ValueError):
        layer(FakeTransport(), url=url)


def test_a_v1_suffix_and_a_path_prefix_are_accepted():
    t = FakeTransport()
    layer(t, url=URL + "/v1/").complete("s", "hi")
    layer(t, url="https://gateway.example/llm").complete("s", "hi")
    assert [c[1] for c in t.calls] == [URL + "/v1/complete", "https://gateway.example/llm/v1/complete"]


def test_tier_and_data_class_are_checked():
    with pytest.raises(ValueError):
        layer(FakeTransport(), tier="huge")
    with pytest.raises(ValueError):
        layer(FakeTransport(), data_class="public")


def test_quadrahelm_prefers_the_layer_when_configured():
    env = {"AJ_LLM_LAYER_URL": URL, "AJ_LLM_LAYER_KEY": KEY,
           "JARVIS_OPENROUTER_KEY": "or-key-0123456789", "JARVIS_MODEL": "google/x"}
    a = Assistant.from_env(FakeTransport(), budget(), env=env)
    assert isinstance(a.provider, AJLayerProvider) and a.provider.model == "standard"
    a = Assistant.from_env(FakeTransport(), budget(), env=dict(env, JARVIS_LLM_LAYER_TIER="fast"))
    assert a.provider.model == "fast"


def test_without_the_layer_the_openrouter_setting_is_unchanged():
    env = {"JARVIS_OPENROUTER_KEY": "or-key-0123456789", "JARVIS_MODEL": "google/x"}
    a = Assistant.from_env(FakeTransport(), budget(), env=env)
    assert type(a.provider).__name__ == "OpenRouterProvider"
    assert Assistant.from_env(FakeTransport(), budget(), env={}) is None
    assert Assistant.from_env(FakeTransport(), None, env={"AJ_LLM_LAYER_URL": URL,
                                                          "AJ_LLM_LAYER_KEY": KEY}) is None


def test_a_bad_layer_address_switches_the_brain_off_rather_than_falling_back():
    env = {"AJ_LLM_LAYER_URL": "http://insecure.example", "AJ_LLM_LAYER_KEY": KEY,
           "JARVIS_OPENROUTER_KEY": "or-key-0123456789", "JARVIS_MODEL": "google/x"}
    assert Assistant.from_env(FakeTransport(), budget(), env=env) is None


def test_the_brain_runs_on_the_layer(tmp_path):
    from runtime.jarvis_brain import Brain
    from runtime.jarvis_commands import respond
    from tests.test_jarvis import make_jarvis
    j, _ = make_jarvis(tmp_path)
    j.poll()
    t = FakeTransport(body=dict(LAYER_OK, text='{"answer": "All quiet."}'))
    j.assistant = Assistant(layer(t))
    j.brain = Brain()
    assert respond(j, "what's up?")["reply"] == "All quiet."
    assert t.calls[0][1] == URL + "/v1/complete"


@pytest.mark.parametrize("cost", [0, 0.0, True, float("inf"), float("nan"), 1e30, -1, "0.01"])
def test_implausible_reported_costs_are_not_believed(cost):
    done = layer(FakeTransport(body=dict(LAYER_OK, cost_usd=cost))).complete("s", "hi")
    assert done.cost_usd == pytest.approx((120 * 24.0 + 8 * 120.0) / 1e6)


def test_zero_cost_is_believed_only_when_no_tokens_were_used():
    body = dict(LAYER_OK, cost_usd=0, usage={"input_tokens": 0, "output_tokens": 0})
    assert layer(FakeTransport(body=body)).complete("s", "hi").cost_usd == 0


@pytest.mark.parametrize("usage", [None, {}, {"input_tokens": None, "output_tokens": None}, {"input_tokens": 0},
                                   {"output_tokens": 0}, {"input_tokens": False, "output_tokens": False},
                                   {"input_tokens": 0.0, "output_tokens": 0.0},
                                   {"input_tokens": -5, "output_tokens": 0}])
def test_r6f1_zero_cost_with_unknown_usage_is_never_counted_as_zero(usage):
    """$0 with missing token counts is unknown: the reservation stands, and it isn't measured."""
    b = budget()
    done = layer(FakeTransport(body=dict(LAYER_OK, cost_usd=0, usage=usage)), budget=b).complete("s", "hi")
    reserved, = b.store.db.execute("SELECT reserved_usd FROM spend").fetchone()
    assert reserved > 0 and b.spent() == pytest.approx(reserved)
    assert done.cost_usd == pytest.approx(reserved)


@pytest.mark.parametrize("cost", [None, "0", -1, True])
def test_r6f1_an_unknown_cost_with_zero_tokens_is_not_priced_at_zero(cost):
    b = budget()
    body = dict(LAYER_OK, cost_usd=cost, usage={"input_tokens": 0, "output_tokens": 0})
    layer(FakeTransport(body=body), budget=b).complete("s", "hi")
    reserved, = b.store.db.execute("SELECT reserved_usd FROM spend").fetchone()
    assert b.spent() == pytest.approx(reserved) and reserved > 0


def test_r6f1_a_refused_reply_reporting_zero_without_usage_is_unknown():
    b = budget()
    with pytest.raises(ProviderError) as e:
        layer(FakeTransport(body=dict(LAYER_OK, cost_usd=0, usage={})), budget=b, pin="openai").complete("s", "hi")
    assert e.value.possibly_billed is True and e.value.billed_usd is None
    reserved, = b.store.db.execute("SELECT reserved_usd FROM spend").fetchone()
    assert b.spent() == pytest.approx(reserved) and reserved > 0


def test_reservation_covers_several_billed_attempts():
    b = budget()
    assert b.price("ajllm", "standard") == (24.0, 120.0)  # six attempts on Opus 5.5 at $4/$20


def test_concurrent_calls_keep_their_own_cost_and_vendor():
    import threading
    gate = threading.Barrier(2)

    class Slow(FakeTransport):
        def __call__(self, method, url, headers, body, timeout):
            gate.wait()
            prompt = json.loads(body)["messages"][0]["content"]
            reply = (dict(LAYER_OK, provider="anthropic", cost_usd=1.0) if prompt == "dear"
                     else dict(LAYER_OK, provider="openai", cost_usd=0.001))
            return 200, json.dumps(reply).encode()
    p = layer(Slow(), budget=budget(BudgetPolicy(total_usd=10.0, max_output_tokens=1024)))
    out = {}

    def run(prompt):
        done = p.complete("s", prompt)
        out[prompt] = (done.cost_usd, done.vendor)
    ts = [threading.Thread(target=run, args=(x,)) for x in ("dear", "cheap")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert out == {"dear": (1.0, "anthropic"), "cheap": (0.001, "openai")}


def test_network_failures_are_provider_errors():
    import urllib.error

    def down(*a):
        raise urllib.error.URLError(TimeoutError("timed out"))
    with pytest.raises(ProviderError) as e:
        layer(down).complete("s", "hi")
    assert "unreachable" in str(e.value) and KEY not in str(e.value)


def test_the_key_never_follows_a_redirect():
    from runtime.providers import urllib_transport, no_redirect_transport
    p = AJLayerProvider(URL, budget(), api_key=KEY, transport=urllib_transport)
    assert p.transport is no_redirect_transport
    t = FakeTransport(status=302, body={})
    with pytest.raises(ProviderError):
        layer(t).complete("s", "hi")
    assert len(t.calls) == 1


def test_no_redirect_transport_refuses_redirects(monkeypatch):
    import urllib.request
    from runtime.providers import _NoRedirect
    req = urllib.request.Request("https://a.example/x", headers={"Authorization": "Bearer k"})
    assert _NoRedirect().redirect_request(req, None, 302, "Found", {}, "https://evil.example/") is None


def test_ipv6_and_port_addresses():
    t = FakeTransport()
    layer(t, url="https://[2001:db8::1]:8443/").complete("s", "hi")
    assert t.calls[0][1] == "https://[2001:db8::1]:8443/v1/complete"
    with pytest.raises(ValueError):
        layer(FakeTransport(), url="https://host.example:99999")
