"""Provider-neutral model adapters: OpenAI, Anthropic and OpenRouter.

Each adapter sends its key only to its own fixed HTTPS host, never logs it,
and goes through ``Budget`` before any request leaves the process. Tests
inject a fake ``Transport`` so no network or paid call is made.
"""
from __future__ import annotations

import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlsplit

from .budget import Budget, BudgetRefused
from .telemetry import numeric_usage

log = logging.getLogger("ledgerslab.providers")

# (status, body) = transport(method, url, headers, body, timeout)
Transport = Callable[[str, str, dict, bytes | None, float], tuple[int, bytes]]


def urllib_transport(method, url, headers, body, timeout):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class ProviderError(Exception):
    """A provider call failed. Messages never contain credentials."""


# Statuses that mean "nothing was produced, try again shortly": rate limits,
# gateway errors and overload. A provider does not bill these, so a retry
# cannot double-charge. Timeouts are NOT retried: the request may have run.
RETRYABLE = frozenset({408, 425, 429, 500, 502, 503, 504, 529})
RETRY_DELAYS = (2.0, 8.0)  # seconds before the second and third attempts


@dataclass(frozen=True)
class Completion:
    provider: str
    vendor: str
    model: str
    text: str
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None  # estimate; None when the model has no known price
    truncated: bool = False  # output hit max_tokens


class Redactor(logging.Filter):
    """Logging filter that masks any configured secret value."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 8]

    def mask(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "[REDACTED]")
        return text

    def filter(self, record):
        record.msg = self.mask(str(record.getMessage()))
        record.args = ()
        return True


class Provider:
    name = ""
    host = ""
    key_env = ""

    def __init__(self, model: str, budget: Budget, api_key: str | None = None,
                 transport: Transport = urllib_transport, timeout: float = 120.0,
                 *, sleep: Callable[[float], None] = time.sleep):
        self.model = model
        self.budget = budget
        self._key = api_key if api_key is not None else os.environ.get(self.key_env, "")
        self.transport = transport
        self.timeout = timeout
        self.sleep = sleep
        self.retries = 0  # transient failures retried by this provider

    def __repr__(self):  # never include the key
        return f"{type(self).__name__}(model={self.model!r})"

    @property
    def vendor(self) -> str:
        """Underlying model vendor, which is what independence is judged on."""
        return self.name

    def _post(self, path: str, headers: dict, payload: dict) -> dict:
        url = f"https://{self.host}{path}"
        if urlsplit(url).hostname != self.host:
            raise ProviderError("refusing to send credentials to an unexpected host")
        data = json.dumps(payload).encode()
        for delay in (*RETRY_DELAYS, None):
            try:
                status, body = self.transport("POST", url, headers, data, self.timeout)
            except urllib.error.URLError as exc:
                # Refused or unreachable before any reply: safe to retry.
                # A timeout may have run the request, so it is raised as is.
                if delay is None or isinstance(getattr(exc, "reason", None), TimeoutError):
                    raise ProviderError(f"{self.name} unreachable") from None
                status, body = 0, b""
            if status not in RETRYABLE and status != 0 or delay is None:
                break
            self.retries += 1
            log.warning("%s HTTP %s; retrying in %.0f s", self.name, status or "unreachable", delay)
            self.sleep(delay)
        if status == 0:
            raise ProviderError(f"{self.name} unreachable")
        if status >= 400:
            kind = "error"
            try:
                err = json.loads(body).get("error", {})
                kind = err.get("type") or err.get("code") or kind
            except (ValueError, AttributeError):
                pass
            raise ProviderError(f"{self.name} HTTP {status} ({str(kind)[:60]})")
        try:
            return json.loads(body)
        except ValueError:
            raise ProviderError(f"{self.name} returned non-JSON") from None

    def complete(self, system: str, prompt: str, max_tokens: int = 256,
                 task: str | None = None) -> Completion:
        return self.chat(system, [{"role": "user", "content": prompt}], max_tokens, task)

    def chat(self, system: str, messages: list[dict], max_tokens: int = 1024,
             task: str | None = None) -> Completion:
        """Multi-turn call. ``messages`` alternate user/assistant text turns."""
        if not self._key:
            raise ProviderError(f"{self.key_env} not configured")
        if not messages or messages[0]["role"] != "user":
            raise ValueError("conversation must start with a user turn")
        prompt_text = system + "".join(m["content"] for m in messages)
        res = self.budget.reserve(self.name, self.model, prompt_text, max_tokens, task)
        started = time.monotonic()
        usage, exact_model = {}, None
        try:
            data = self._request(system, messages, max_tokens)
            model = data.get("model")
            if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,200}", model):
                exact_model = model
            usage = numeric_usage(data.get("usage"))
            text, tin, tout = self._parse(data)
            truncated = self._truncated(data)
        except BaseException:
            # The request may have been billed; retain the reservation estimate.
            self.budget.settle(res, None, None, response_model=exact_model,
                               duration=time.monotonic() - started, status="error", usage=usage)
            raise
        spent = self.budget.settle(res, tin, tout, response_model=exact_model,
                                   duration=time.monotonic() - started, usage=usage)
        return Completion(self.name, self.vendor, exact_model or self.model, text, tin, tout,
                          spent, truncated)

    def _truncated(self, data) -> bool:
        return False

    def _request(self, system, messages, max_tokens) -> dict:
        raise NotImplementedError

    def _parse(self, data) -> tuple[str, int | None, int | None]:
        raise NotImplementedError


class OpenAIProvider(Provider):
    name, host, key_env = "openai", "api.openai.com", "OPENAI_API_KEY"

    def _request(self, system, messages, max_tokens):
        return self._post("/v1/chat/completions",
                          {"Authorization": f"Bearer {self._key}",
                           "Content-Type": "application/json"},
                          {"model": self.model, "max_completion_tokens": max_tokens,
                           "messages": [{"role": "system", "content": system}, *messages]})

    def _truncated(self, data):
        return ((data.get("choices") or [{}])[0].get("finish_reason") == "length")

    def _parse(self, data):
        usage = data.get("usage") or {}
        choices = data.get("choices") or [{}]
        text = (choices[0].get("message") or {}).get("content") or ""
        return text, usage.get("prompt_tokens"), usage.get("completion_tokens")


class OpenRouterProvider(OpenAIProvider):
    name, host, key_env = "openrouter", "openrouter.ai", "OPENROUTER_API_KEY"

    def key_limit(self) -> dict:
        """Read this key's hard credit limit (metadata call, no model usage).
        Returns booleans only, so the result is safe for public logs."""
        if not self._key:
            raise ProviderError(f"{self.key_env} not configured")
        status, body = self.transport("GET", f"https://{self.host}/api/v1/key",
                                      {"Authorization": f"Bearer {self._key}"}, None,
                                      self.timeout)
        if status >= 400:
            raise ProviderError(f"openrouter HTTP {status}")
        data = (json.loads(body) or {}).get("data") or {}
        budgets = [b for b in data.get("budgets") or [] if b.get("limit_usd") is not None]
        limit_set = data.get("limit") is not None or bool(budgets) or bool(
            data.get("effective_budget"))
        remaining = data.get("limit_remaining")
        limit = data.get("limit")
        low = bool(limit and remaining is not None and remaining < 0.1 * limit)
        return {"hard_limit_set": limit_set, "verified_via_api": True,
                "remaining_below_10_percent": low}

    @property
    def vendor(self) -> str:
        # "google/gemini-..." is a Google model even though routed via OpenRouter.
        return self.model.split("/", 1)[0] if "/" in self.model else "openrouter"

    def fallback_models(self) -> list[str]:
        """Same-vendor fallbacks from LEDGERSLAB_OPENROUTER_FALLBACK_MODELS.
        Another vendor's model is dropped: a fallback must never change who
        did the work, or the independence of the reviews would be lost."""
        raw = os.environ.get("LEDGERSLAB_OPENROUTER_FALLBACK_MODELS", "")
        out = []
        for m in (x.strip() for x in raw.split(",")):
            if (m and m != self.model and m not in out and "/" in m
                    and re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,200}", m)
                    and m.split("/", 1)[0] == self.vendor):
                out.append(m)
        return out[:2]  # OpenRouter accepts at most three models in all

    def _request(self, system, messages, max_tokens):
        payload = {"model": self.model, "max_tokens": max_tokens,
                   "messages": [{"role": "system", "content": system}, *messages]}
        fallbacks = self.fallback_models()
        if fallbacks:
            payload["models"] = [self.model, *fallbacks]
        return self._post("/api/v1/chat/completions",
                          {"Authorization": f"Bearer {self._key}",
                           "Content-Type": "application/json"}, payload)


class AnthropicProvider(Provider):
    name, host, key_env = "anthropic", "api.anthropic.com", "ANTHROPIC_API_KEY"
    api_version = "2026-10-21"
    effort = "low"

    def _request(self, system, messages, max_tokens):
        return self._post("/v1/messages",
                          {"x-api-key": self._key, "anthropic-version": self.api_version,
                           "content-type": "application/json"},
                          {"model": self.model, "max_tokens": max_tokens, "system": system,
                           "output_config": {"effort": self.effort},
                           "messages": list(messages)})

    def _truncated(self, data):
        return data.get("stop_reason") == "max_tokens"

    def _parse(self, data):
        if data.get("stop_reason") == "refusal":
            raise ProviderError("anthropic refused the request")
        usage = data.get("usage") or {}
        text = "".join(b.get("text", "") for b in data.get("content", [])
                       if b.get("type") == "text")
        return text, usage.get("input_tokens"), usage.get("output_tokens")


ADAPTERS = {"openai": OpenAIProvider, "anthropic": AnthropicProvider,
            "openrouter": OpenRouterProvider}
DEFAULT_MODELS = {"openai": "gpt-6.2-sol", "anthropic": "claude-opus-5-5",
                  "openrouter": "google/gemini-3.6-flash"}


def provider_limit_status(providers: list[Provider]) -> dict:
    """Which providers have a verifiable hard spending limit. OpenAI and
    Anthropic do not expose project or workspace limits to standard API
    keys, so those are reported as set in the provider console only."""
    out = {}
    for p in providers:
        if isinstance(p, OpenRouterProvider):
            try:
                out[p.name] = p.key_limit()
            except ProviderError as exc:
                out[p.name] = {"hard_limit_set": None, "verified_via_api": False,
                               "error": str(exc)}
        else:
            out[p.name] = {"hard_limit_set": None, "verified_via_api": False,
                           "note": "not readable with a standard API key; set and check "
                                   "in the provider console"}
    return out


def make_provider(name: str, budget: Budget, model: str | None = None, **kw) -> Provider:
    if name not in ADAPTERS:
        raise ValueError(f"unknown provider {name!r}")
    model = model or os.environ.get(f"LEDGERSLAB_{name.upper()}_MODEL") or DEFAULT_MODELS[name]
    return ADAPTERS[name](model, budget, **kw)


__all__ = ["ADAPTERS", "AnthropicProvider", "BudgetRefused", "Completion", "OpenAIProvider",
           "OpenRouterProvider", "Provider", "ProviderError", "Redactor", "make_provider",
           "provider_limit_status",
           "urllib_transport"]
