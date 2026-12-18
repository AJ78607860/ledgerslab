"""Transient retries and same-vendor model fallbacks; no network."""
import json
import urllib.error

import pytest

from runtime.providers import (RETRY_DELAYS, AnthropicProvider, OpenRouterProvider,
                               ProviderError)
from tests.test_providers import ANTHROPIC_OK, KEY, OPENAI_OK, budget


class Sequence:
    """Replies in order; an Exception item is raised instead."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append(json.loads(body))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        status, data = reply
        return status, json.dumps(data).encode()


def provider(cls, transport, model, **kw):
    slept = []
    p = cls(model, budget(), api_key=KEY, transport=transport, sleep=slept.append, **kw)
    return p, slept


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 529])
def test_transient_status_is_retried_then_succeeds(status):
    t = Sequence((status, {"error": {"type": "overloaded"}}), (200, ANTHROPIC_OK))
    p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
    assert p.chat("s", [{"role": "user", "content": "hi"}], 16).text == "OK"
    assert len(t.calls) == 2 and slept == [RETRY_DELAYS[0]] and p.retries == 1


def test_gives_up_after_three_attempts():
    t = Sequence((503, {"error": {"type": "unavailable"}}))
    p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
    with pytest.raises(ProviderError, match="HTTP 503"):
        p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert len(t.calls) == 3 and slept == list(RETRY_DELAYS)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_client_errors_are_not_retried(status):
    t = Sequence((status, {"error": {"type": "bad"}}))
    p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
    with pytest.raises(ProviderError):
        p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert len(t.calls) == 1 and slept == []


def test_unreachable_is_retried_but_a_timeout_is_not():
    t = Sequence(urllib.error.URLError(ConnectionRefusedError()), (200, ANTHROPIC_OK))
    p, _ = provider(AnthropicProvider, t, "claude-opus-5-5")
    assert p.chat("s", [{"role": "user", "content": "hi"}], 16).text == "OK"

    t = Sequence(urllib.error.URLError(TimeoutError()), (200, ANTHROPIC_OK))
    p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
    with pytest.raises(ProviderError, match="unreachable"):
        p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert len(t.calls) == 1 and slept == []


def test_openrouter_sends_same_vendor_fallbacks_only(monkeypatch):
    monkeypatch.setenv("LEDGERSLAB_OPENROUTER_FALLBACK_MODELS",
                       "google/gemini-3.6-pro, openai/gpt-6.2-sol, google/gemini-3.6-flash,"
                       " google/gemini-3.5-flash, google/x y, google/gemini-3.4")
    t = Sequence((200, {**OPENAI_OK, "model": "google/gemini-3.6-pro"}))
    p, _ = provider(OpenRouterProvider, t, "google/gemini-3.6-flash")
    c = p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert t.calls[0]["models"] == ["google/gemini-3.6-flash", "google/gemini-3.6-pro",
                                    "google/gemini-3.5-flash"]
    assert c.vendor == "google" and c.model == "google/gemini-3.6-pro"


def test_openrouter_without_fallbacks_sends_no_models_list(monkeypatch):
    monkeypatch.delenv("LEDGERSLAB_OPENROUTER_FALLBACK_MODELS", raising=False)
    t = Sequence((200, OPENAI_OK))
    p, _ = provider(OpenRouterProvider, t, "google/gemini-3.6-flash")
    p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert "models" not in t.calls[0]
