"""The administrator's weekly budget and the OpenRouter key's own limit,
shared by all configured pilot models.

The key's own limit (weekly-resetting or non-resetting, at most the
configured weekly budget) stays the provider-side source of truth and is
never changed here.
The runtime additionally enforces the weekly budget against the aggregate
charges OpenRouter reports for the key this UTC week, including BYOK charges
when the key's limit does not already include them. Every run, and every other
workflow that uses the same key, therefore draws on one weekly allowance.
"""
from __future__ import annotations

import json
import math
import re

from .budget import cost
from .providers import OpenRouterProvider, ProviderError, urllib_transport

# OpenRouter vendor prefixes a model may come from. The work team is still
# at least three distinct vendors for autonomous work. Manual pilots retain three.
VENDORS = ("openai", "anthropic", "x-ai", "google", "moonshotai", "deepseek", "qwen", "mistralai")
BENCH_MAX_MODELS = 8


def _positive(value) -> bool:
    return type(value) in (int, float) and 0 < value and math.isfinite(value)


def _amount(value) -> bool:
    return type(value) in (int, float) and 0 <= value and math.isfinite(value)


_MASKED_KEY = re.compile(r"sk-or-v1-([0-9A-Za-z]{3})\.\.\.([0-9A-Za-z]{3,4})")


def masked_key_matches(label, key: str) -> bool:
    """GET /api/v1/key reports ``label`` as a masked copy of the key itself
    (for example ``sk-or-v1-120...7a3``), not the key's display name. Accept it
    only when it is consistent with the key actually in use."""
    match = _MASKED_KEY.fullmatch(label) if isinstance(label, str) else None
    return bool(match and key.startswith("sk-or-v1-") and len(key) > 16
                and key[9:12] == match.group(1) and key.endswith(match.group(2)))


def _unverified(reason: str) -> ProviderError:
    # The reason names the failed check only; never key material or amounts.
    return ProviderError(f"weekly OpenRouter cap could not be verified: {reason}")


def weekly_aggregate(data: dict) -> float:
    """Credit usage plus external BYOK charges this UTC week (OpenRouter reports
    them separately whatever the key's BYOK-in-limit flag says)."""
    return data["usage_weekly"] + data["byok_usage_weekly"]


def weekly_remaining(data: dict, cap: float) -> float:
    """Spendable USD this week, or raise if the key cannot be verified.

    The key's limit is enforced atomically by OpenRouter across every consumer
    of the key. When that limit excludes BYOK, BYOK charges would escape the
    atomic ceiling, so the key is accepted only while it reports no BYOK usage
    this week: all spend is then credit spend, capped by the provider.
    """
    checks = (
        (isinstance(data, dict), "key metadata is not an object"),
        (isinstance(data, dict) and _positive(data.get("limit")), "key has no positive credit limit"),
        (isinstance(data, dict) and _positive(data.get("limit")) and data["limit"] <= cap,
         "key credit limit is above the configured weekly budget or the agents' share of it"),
        (isinstance(data, dict) and "limit_reset" in data
         and data.get("limit_reset") in (None, "weekly"),
         "key limit must reset weekly or never"),
        (isinstance(data, dict) and _amount(data.get("limit_remaining"))
         and _positive(data.get("limit")) and data["limit_remaining"] <= data["limit"],
         "key limit_remaining is missing or inconsistent"),
        (isinstance(data, dict) and _amount(data.get("usage_weekly")),
         "key usage_weekly is missing"),
        (isinstance(data, dict) and _amount(data.get("byok_usage_weekly")),
         "key byok_usage_weekly is missing"),
        (isinstance(data, dict) and data.get("is_provisioning_key") is not True
         and data.get("is_management_key") is not True,
         "a management or provisioning key cannot make paid calls"),
    )
    for ok, reason in checks:
        if not ok:
            raise _unverified(reason)
    if data.get("include_byok_in_limit") is not True and data["byok_usage_weekly"] > 0:
        raise ProviderError("BYOK charges are outside the key's provider ceiling; "
                            "weekly OpenRouter budget cannot be enforced atomically")
    remaining = min(data["limit_remaining"], cap - weekly_aggregate(data))
    if not remaining > 0:
        raise ProviderError("weekly OpenRouter budget exhausted, including provider charges")
    return remaining


class PilotOpenRouter(OpenRouterProvider):
    """All pilot calls use this dedicated key, while review tracks model vendors."""

    def __init__(self, model, budget, key, label, cap, transport=urllib_transport):
        super().__init__(model, budget, api_key=key, transport=transport)
        self.label, self.cap = label, cap

    def metadata(self, endpoint):
        try:
            status, body = self.transport("GET", f"https://{self.host}{endpoint}",
                                          {"Authorization": f"Bearer {self._key}"}, None, 30)
            if status == 200:
                return json.loads(body)["data"]
        except (KeyError, OSError, TypeError, ValueError):
            pass
        raise ProviderError("OpenRouter pilot metadata unavailable")

    def verify_cap(self):
        data = self.metadata("/api/v1/key")
        # The configured label must identify this key: either OpenRouter's
        # display name (``name``, or ``label`` where it carries the name), or
        # the masked key that GET /api/v1/key reports as ``label``, checked
        # against the key actually in use.
        if not isinstance(data, dict):
            raise _unverified("key metadata is not an object")
        if (self.label not in (data.get("label"), data.get("name"))
                and not masked_key_matches(data.get("label"), self._key)):
            raise _unverified("key does not match LEDGERSLAB_PILOT_KEY_LABEL")
        return weekly_remaining(data, self.cap)

    def _request(self, system, messages, max_tokens):
        remaining = self.verify_cap()
        rates = self.budget.price(self.name, self.model)
        prompt_bytes = len(system.encode()) + sum(len(message["content"].encode()) + 16
                                                  for message in messages)
        if rates is None or cost(rates, prompt_bytes + 32, max_tokens) > remaining:
            raise ProviderError("remaining provider credit does not cover the requested token bound")
        response = self._post("/api/v1/chat/completions",
                              {"Authorization": f"Bearer {self._key}",
                               "Content-Type": "application/json"},
                              {"model": self.model, "max_tokens": max_tokens,
                               "provider": {"allow_fallbacks": False},
                               "messages": [{"role": "system", "content": system}, *messages]})
        model = response.get("model")
        if not isinstance(model, str) or model.split("/", 1)[0] != self.vendor:
            raise ProviderError("pilot response vendor could not be verified")
        return response


def pilot_providers(env, budget, transport=urllib_transport, bench=False, *, workforce=False, qa=False):
    """No fallback to credentials whose project caps cannot be verified.
    ``bench``: the benchmark compares 2 to BENCH_MAX_MODELS models from distinct
    known vendors. Only the autonomous workforce may use extra vendors."""
    key = env.get("LEDGERSLAB_PILOT_OPENROUTER_KEY")
    label = env.get("LEDGERSLAB_PILOT_KEY_LABEL")
    configured = env.get("LEDGERSLAB_PILOT_MODELS", "")
    if workforce and not bench:
        configured = env.get("LEDGERSLAB_WORKFORCE_MODELS") or configured
    if qa and not bench:
        # Quadrahelm QA may use a longer list of its own, so a fourth (or later)
        # company keeps the review-fix loop going when three are used up. The
        # agents' own list (LEDGERSLAB_PILOT_MODELS) is not changed by this.
        configured = env.get("LEDGERSLAB_QA_MODELS") or configured
    models = [model.strip() for model in configured.split(",")]
    cap = budget.policy.key_cap if budget.policy else None
    vendors = {model.split("/", 1)[0] for model in models if "/" in model}
    if not key or not label:
        raise ProviderError("the OpenRouter key and its exact label are required")
    if not cap:
        raise ProviderError("a weekly budget is required")
    if bench:
        if not (2 <= len(models) <= BENCH_MAX_MODELS) or len(vendors) != len(models) or not vendors <= set(VENDORS):
            raise ProviderError(f"the benchmark compares 2 to {BENCH_MAX_MODELS} explicit model IDs from distinct known vendors")
    elif workforce or qa:
        if (len(models) < 3 or (qa and len(models) > BENCH_MAX_MODELS) or len(vendors) != len(models) or not vendors <= set(VENDORS)
                or any(not m.partition("/")[2].strip() for m in models)):
            raise ProviderError("configure at least three explicit models from distinct known vendors")
    elif len(models) != 3 or len(vendors) != 3 or not vendors <= set(VENDORS):
        raise ProviderError("configure exactly three explicit model IDs from distinct pilot vendors")
    providers = [PilotOpenRouter(model, budget, key, label, cap, transport) for model in models]
    providers[0].verify_cap()
    entries = providers[0].metadata("/api/v1/models")
    if not isinstance(entries, list):
        raise ProviderError("OpenRouter model pricing unavailable")
    prices = {entry["id"]: entry["pricing"] for entry in entries if entry.get("pricing")}
    for model in models:
        try:
            pricing = prices[model]
            if float(pricing.get("request") or 0) != 0:
                raise ValueError
            rate = (
                max(float(pricing["prompt"]), float(pricing.get("input_cache_write") or 0)) * 1_000_000,
                max(float(pricing["completion"]),
                    float(pricing.get("internal_reasoning") or 0)) * 1_000_000,
            )
            if not all(_positive(value) for value in rate):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ProviderError("pilot model pricing missing or invalid") from None
        budget.prices[("openrouter", model)] = rate
    return providers
