"""Transient retries of provider calls; no network."""
import json
import socket
import urllib.error

import pytest

from runtime.providers import (RETRY_DELAYS, AnthropicProvider, OpenRouterProvider,
                               ProviderError)


def waited(slept, n):
    """Each wait is its base delay plus up to a quarter of jitter."""
    return len(slept) == n and all(RETRY_DELAYS[i] <= w <= RETRY_DELAYS[i] * 1.25
                                   for i, w in enumerate(slept))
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


@pytest.mark.parametrize("status", [429, 502, 503, 529])
def test_transient_status_is_retried_then_succeeds(status):
    t = Sequence((status, {"error": {"type": "overloaded"}}), (200, ANTHROPIC_OK))
    p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
    assert p.chat("s", [{"role": "user", "content": "hi"}], 16).text == "OK"
    assert len(t.calls) == 2 and waited(slept, 1) and p.retries == 1


def test_gives_up_after_three_attempts():
    t = Sequence((503, {"error": {"type": "unavailable"}}))
    p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
    with pytest.raises(ProviderError, match="HTTP 503"):
        p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert len(t.calls) == 3 and waited(slept, 2)


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 422, 500, 504])
def test_client_errors_are_not_retried(status):
    t = Sequence((status, {"error": {"type": "bad"}}))
    p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
    with pytest.raises(ProviderError):
        p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert len(t.calls) == 1 and slept == []


def test_only_a_connection_that_never_opened_is_retried():
    for reason in (ConnectionRefusedError(), socket.gaierror()):
        t = Sequence(urllib.error.URLError(reason), (200, ANTHROPIC_OK))
        p, _ = provider(AnthropicProvider, t, "claude-opus-5-5")
        assert p.chat("s", [{"role": "user", "content": "hi"}], 16).text == "OK"
    # A timeout, a reset or a TLS failure may come after the request ran.
    for reason in (TimeoutError(), ConnectionResetError(), OSError("ssl")):
        t = Sequence(urllib.error.URLError(reason), (200, ANTHROPIC_OK))
        p, slept = provider(AnthropicProvider, t, "claude-opus-5-5")
        with pytest.raises(ProviderError, match="unreachable"):
            p.chat("s", [{"role": "user", "content": "hi"}], 16)
        assert len(t.calls) == 1 and slept == []


def test_a_retried_call_is_one_reservation_and_one_charge():
    t = Sequence((429, {"error": {"type": "rate_limit"}}), (200, ANTHROPIC_OK))
    p, _ = provider(AnthropicProvider, t, "claude-opus-5-5")
    before = p.budget.spent()
    c = p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert round(p.budget.spent() - before, 9) == round(c.cost_usd or 0, 9)


def test_openrouter_never_sends_a_models_list(monkeypatch):
    # Model fallbacks were dropped (QA on #133): they were priced at the primary
    # model and never reached the pilot path. OpenRouter settings stay unchanged.
    monkeypatch.setenv("LEDGERSLAB_OPENROUTER_FALLBACK_MODELS", "google/gemini-3.6-pro")
    t = Sequence((200, OPENAI_OK))
    p, _ = provider(OpenRouterProvider, t, "google/gemini-3.6-flash")
    p.chat("s", [{"role": "user", "content": "hi"}], 16)
    assert "models" not in t.calls[0]
