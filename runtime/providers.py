"""Provider-neutral model adapters: OpenAI, Anthropic and OpenRouter.

Each adapter sends its key only to its own fixed HTTPS host, never logs it,
and goes through ``Budget`` before any request leaves the process. Tests
inject a fake ``Transport`` so no network or paid call is made.
"""
from __future__ import annotations

import json
import threading
import math
import logging
import os
import random
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # a redirect comes back as its own status; credentials never follow it


def no_redirect_transport(method, url, headers, body, timeout):
    """``urllib_transport`` that never follows a redirect, for services whose
    address is configured rather than fixed (the key must not go anywhere else)."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    opener = urllib.request.build_opener(
        _NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class ProviderError(Exception):
    """A provider call failed. Messages never contain credentials."""


# Statuses that mean "refused before any generation, try again shortly":
# rate limits (429), service unavailable (503) and overload (529). 500, 502,
# 504 and 408 are NOT retried (OpenRouter can return 502 after a model ran): the
# model may have generated (and billed) before the error, and one budget
# reservation must not cover several billed attempts. Timeouts are not retried
# for the same reason.
RETRYABLE = frozenset({429, 503, 529})
RETRY_DELAYS = (2.0, 8.0)  # seconds before the second and third attempts, plus a little jitter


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
    usage: dict = field(default_factory=dict)  # numeric provider usage (cached, reasoning...)
    # False when the service reported no usage and no price, so cost_usd is this
    # side's estimate, not a measurement. Spend limits must not treat it as known.
    measured: bool = True


CACHE = {"type": "ephemeral"}


def cached_blocks(text: str) -> list[dict]:
    """A prompt as one text block marked for the provider's prompt cache."""
    return [{"type": "text", "text": text, "cache_control": dict(CACHE)}]


def mark_newest_turn(messages: list[dict]) -> list[dict]:
    """A copy of the conversation with the newest user turn marked as a cache
    breakpoint, so the next call reads everything before it from the cache.
    The runtime's own messages (and its budget estimate) are left untouched."""
    out = [dict(m) for m in messages]
    if len(out) < 2:
        return out  # the system prompt is cached; a breakpoint pays off from the next turn
    for m in reversed(out):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            m["content"] = cached_blocks(m["content"])
            break
    return out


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
        url = self._url(path)
        if urlsplit(url).netloc != self.host:
            raise ProviderError("refusing to send credentials to an unexpected host")
        data = json.dumps(payload).encode()
        for delay in (*RETRY_DELAYS, None):
            try:
                status, body = self.transport("POST", url, headers, data, self.timeout)
            except urllib.error.URLError as exc:
                # Only a connection that never opened (refused, or the name did
                # not resolve) is safe to retry: nothing was sent. A reset, a TLS
                # failure or a timeout may come after the request ran.
                reason = getattr(exc, "reason", None)
                unsent = isinstance(reason, (ConnectionRefusedError, socket.gaierror))
                if delay is None or not unsent:
                    error = ProviderError(f"{self.name} unreachable")
                    error.possibly_billed = not unsent
                    raise error from None
                status, body = 0, b""
            if status not in RETRYABLE and status != 0 or delay is None:
                break
            self.retries += 1
            log.warning("%s HTTP %s; retrying in %.0f s", self.name, status or "unreachable", delay)
            self.sleep(delay + random.uniform(0, delay / 4))   # jitter: do not retry in step
        if status == 0:
            raise ProviderError(f"{self.name} unreachable")
        if status >= 300:  # includes a redirect that was not followed
            kind = "error"
            try:
                err = json.loads(body).get("error", {})
                kind = err if isinstance(err, str) else (err.get("type") or err.get("code") or kind)
            except (ValueError, AttributeError):
                pass
            raise ProviderError(f"{self.name} HTTP {status} ({str(kind)[:60]})")
        try:
            return json.loads(body)
        except ValueError:
            raise ProviderError(f"{self.name} returned non-JSON") from None

    def _url(self, path: str) -> str:
        return f"https://{self.host}{path}"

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
        except BaseException as exc:
            # Only an explicit pre-send failure can release the weekly hold.
            if isinstance(exc, ProviderError) and getattr(exc, "possibly_billed", None) is False:
                self.budget.release(res)
                raise
            # The request may have been billed; retain the reservation estimate,
            # and say so to callers that keep their own per-task limits.
            try:
                exc.possibly_billed = getattr(exc, "possibly_billed", True)
            except Exception:  # noqa: BLE001, S110  an exception that refuses attributes
                pass
            # A charge the service reported for a reply that was then refused
            # (a Layer answer from the wrong vendor) is known: it settles at that
            # figure, not at the estimate (QA on #247, R1-F3).
            billed = getattr(exc, "billed_usd", None)
            self.budget.settle(res, None, None, response_model=exact_model,
                               duration=time.monotonic() - started, status="error", usage=usage,
                               actual_usd=billed)
            raise
        actual = self._actual_cost()
        spent = self.budget.settle(res, tin, tout, response_model=exact_model,
                                   duration=time.monotonic() - started, usage=usage,
                                   actual_usd=actual)
        # Settled from the service's own figure or from counted tokens: measured.
        # With neither, settle() falls back to the reservation's character
        # estimate: an estimate, not a measurement (QA counts its own worst case).
        return Completion(self.name, self.vendor, exact_model or self.model, text, tin, tout,
                          spent, truncated, usage,
                          measured=actual is not None or (tin is not None and tout is not None))

    def _truncated(self, data) -> bool:
        return False

    def _actual_cost(self) -> float | None:
        """The cost the service reported for the last call, if it reports one;
        otherwise the spend controls price the tokens themselves."""
        return None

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

    def _request(self, system, messages, max_tokens):
        from .policy import explicit_cache, reasoning_cap
        if explicit_cache(self.vendor):
            system_msg = {"role": "system", "content": cached_blocks(system)}
            messages = mark_newest_turn(messages)
        else:
            system_msg = {"role": "system", "content": system}
        payload = {"model": self.model, "max_tokens": max_tokens,
                   "messages": [system_msg, *messages],
                   "usage": {"include": True}}  # report the actual charge, cache discounts included
        cap = reasoning_cap(self.vendor, max_tokens)
        if cap:
            # Leave room for the visible reply (runtime/policy.py).
            payload["reasoning"] = {"max_tokens": cap}
        return self._post("/api/v1/chat/completions",
                          {"Authorization": f"Bearer {self._key}",
                           "Content-Type": "application/json"}, payload)


class AJLayerProvider(Provider):
    """AJ's own LLM Layer (github.com/AJ78607860/AJ-LLM-Layer), ``POST /v1/complete``.

    The Layer holds the provider keys and picks the model for each call from
    evidence of correct answers and price; this side sends only its own app key
    for the Layer. ``model`` here is the tier asked for (``fast``, ``standard``
    or ``smart``). The Layer may escalate to a stronger tier, so the spend
    controls reserve at the Layer's most expensive model (see
    ``budget.DEFAULT_PRICES``) and then record the cost the Layer reports.
    """
    name, key_env = "ajllm", "AJ_LLM_LAYER_KEY"
    TIERS = ("fast", "standard", "smart")
    # Ledger's Lab's vendor names (what independence is judged on) and the
    # Layer's provider names, where they differ.
    LAYER_NAMES = {"x-ai": "xai"}
    VENDOR_NAMES = {"xai": "x-ai"}

    def __init__(self, base_url: str, budget: Budget, tier: str = "standard",
                 data_class: str = "personal", purpose: str = "quadrahelm",
                 pin: str | None = None, model_pin: str | None = None, **kw):
        """``pin``: answer only from this vendor (Ledger's Lab's name, such as
        ``openai`` or ``anthropic``). The Layer is asked to narrow to it, and a
        reply from any other vendor is refused, so a reviewer's independence
        from the author holds whatever the Layer would have chosen.
        ``model_pin``: one exact model of that vendor, when wanted."""
        if pin is not None and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", pin):
            raise ValueError("the vendor pin must be a vendor name such as openai")
        # One spelling per vendor (``xai`` and ``x-ai`` are the same company), so
        # the pin matches the normalised reply and duplicates are seen (QA on #247, R1-F4).
        pin = self.canonical(pin)
        if model_pin is not None and (pin is None
                                      or not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,100}", model_pin)):
            raise ValueError("a model pin needs a vendor pin and a plain model ID")
        self.pin, self.model_pin = pin, model_pin
        parts = urlsplit((base_url or "").strip())
        if parts.scheme != "https" or not parts.hostname or parts.query or parts.fragment:
            raise ValueError("AJ_LLM_LAYER_URL must be an https:// address")
        if tier not in self.TIERS:
            raise ValueError(f"tier must be one of {', '.join(self.TIERS)}")
        if data_class not in ("personal", "non_personal"):
            raise ValueError("data_class must be personal or non_personal")
        try:
            port = parts.port
        except ValueError:
            raise ValueError("AJ_LLM_LAYER_URL has an invalid port") from None
        name = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        self.host = name if port is None else f"{name}:{port}"
        self.base_path = parts.path.rstrip("/")
        if self.base_path.endswith("/v1"):
            self.base_path = self.base_path[:-3]
        self.data_class, self.purpose = data_class, purpose
        # Per-thread: the Tower answers several people at once with one provider.
        self._last = threading.local()
        if kw.get("transport", urllib_transport) is urllib_transport:
            kw["transport"] = no_redirect_transport
        super().__init__(tier, budget, **kw)

    @classmethod
    def canonical(cls, vendor: str | None) -> str | None:
        """Ledger's Lab's name for a vendor, whichever spelling was given."""
        return None if vendor is None else cls.VENDOR_NAMES.get(vendor, vendor)

    @property
    def vendor(self) -> str:
        # Pinned: always the pin (a reply from anyone else is refused in _parse).
        # Otherwise unknown until the Layer answers; then the provider it actually
        # used, for this thread.
        if self.pin:
            return self.pin
        return getattr(self._last, "vendor", None) or "ajllm"

    def _url(self, path):
        return f"https://{self.host}{self.base_path}{path}"

    def _request(self, system, messages, max_tokens):
        self._last.cost, self._last.vendor = None, None
        payload = {"system": system, "messages": messages, "tier": self.model,
                   "data_class": self.data_class, "purpose": self.purpose,
                   "max_tokens": max_tokens,
                   "timeout_seconds": max(1.0, min(self.timeout - 2.0, 600.0))}
        if self.pin:
            payload["providers"] = [self.LAYER_NAMES.get(self.pin, self.pin)]
            if self.model_pin:
                payload["model"] = self.model_pin
        return self._post("/v1/complete",
                          {"Authorization": f"Bearer {self._key}",
                           "Content-Type": "application/json"}, payload)

    def _parse(self, data):
        usage = data.get("usage") or {}
        # A count that isn't a whole number of 0 or more is unknown, not zero (QA on #247, R6-F1).
        tin, tout = (n if type(n) is int and n >= 0 else None
                     for n in (usage.get("input_tokens"), usage.get("output_tokens")))
        self._last.cost = _plausible_cost(data.get("cost_usd"), tin, tout)
        if self._last.cost is None and tin == 0 and tout == 0:
            tin = tout = None        # no believable cost and no usage: nothing to price, so unknown
        vendor = data.get("provider")
        if isinstance(vendor, str) and re.fullmatch(r"[a-z0-9_-]{1,40}", vendor):
            self._last.vendor = self.VENDOR_NAMES.get(vendor, vendor)
        refused = None
        if self.pin and getattr(self._last, "vendor", None) != self.pin:
            # Fail closed: the call was made (and may be billed), but an answer
            # from another vendor, or from an unnamed one, is never used.
            refused = ProviderError(f"the Layer answered from {self._last.vendor or 'an unnamed provider'}, "
                                    f"not the pinned {self.pin}")
        elif self.model_pin and data.get("model") != self.model_pin:
            refused = ProviderError(f"the Layer answered from another model, not the pinned {self.model_pin}")
        if refused is not None:
            # Billed and refused: the reported charge (already checked by
            # _plausible_cost) travels with the error; None when unknown.
            refused.possibly_billed = True
            refused.billed_usd = self._last.cost
            raise refused
        return (data.get("text") or ""), tin, tout

    def _actual_cost(self):
        return getattr(self._last, "cost", None)


MAX_REPORTED_USD = 50.0  # one chat call never costs this; anything above is not believed


def _plausible_cost(cost, input_tokens, output_tokens) -> float | None:
    """A cost the Layer reported, or None (then the tokens are priced at the
    ceiling). A boolean, non-finite, negative or absurd value is not believed,
    and neither is $0 unless the Layer also reports exactly zero tokens each
    way: missing counts mean unknown usage, never no usage (QA on #247, R6-F1)."""
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    cost = float(cost)
    if not math.isfinite(cost) or cost < 0 or cost > MAX_REPORTED_USD:
        return None
    if cost == 0 and not (input_tokens == 0 and output_tokens == 0):
        return None
    return cost


class AnthropicProvider(Provider):
    name, host, key_env = "anthropic", "api.anthropic.com", "ANTHROPIC_API_KEY"
    api_version = "2026-10-21"
    effort = "low"

    def _request(self, system, messages, max_tokens):
        return self._post("/v1/messages",
                          {"x-api-key": self._key, "anthropic-version": self.api_version,
                           "content-type": "application/json"},
                          {"model": self.model, "max_tokens": max_tokens,
                           "system": cached_blocks(system),
                           "output_config": {"effort": self.effort},
                           "messages": mark_newest_turn(messages)})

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
