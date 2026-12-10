"""The administrator's weekly budget and the OpenRouter key's own limit,
shared by all three pilot models.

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

from .budget import cost
from .providers import OpenRouterProvider, ProviderError, urllib_transport

VENDORS = ("openai", "anthropic", "x-ai", "google")


def _positive(value) -> bool:
    return type(value) in (int, float) and 0 < value and math.isfinite(value)


def _amount(value) -> bool:
    return type(value) in (int, float) and 0 <= value and math.isfinite(value)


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
    if (not isinstance(data, dict) or not _positive(data.get("limit"))
            or data["limit"] > cap or "limit_reset" not in data
            or data.get("limit_reset") not in (None, "weekly")
            or not _amount(data.get("limit_remaining"))
            or data["limit_remaining"] > data["limit"]
            or not _amount(data.get("usage_weekly"))
            or not _amount(data.get("byok_usage_weekly"))
            or data.get("is_provisioning_key") is True or data.get("is_management_key") is True):
        raise ProviderError("weekly OpenRouter cap could not be verified")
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
        # OpenRouter reports the key's display name as ``label`` (newer
        # responses may also carry ``name``); either must match exactly.
        if not isinstance(data, dict) or self.label not in (data.get("label"), data.get("name")):
            raise ProviderError("weekly OpenRouter cap could not be verified")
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


def pilot_providers(env, budget, transport=urllib_transport):
    """No fallback to credentials whose project caps cannot be verified."""
    key = env.get("LEDGERSLAB_PILOT_OPENROUTER_KEY")
    label = env.get("LEDGERSLAB_PILOT_KEY_LABEL")
    models = [model.strip() for model in env.get("LEDGERSLAB_PILOT_MODELS", "").split(",")]
    cap = budget.policy.weekly_cap if budget.policy else None
    vendors = {model.split("/", 1)[0] for model in models if "/" in model}
    if not key or not label:
        raise ProviderError("the OpenRouter key and its exact label are required")
    if not cap:
        raise ProviderError("a weekly budget is required")
    if len(models) != 3 or len(vendors) != 3 or not vendors <= set(VENDORS):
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
