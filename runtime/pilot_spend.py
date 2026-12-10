"""A dedicated, non-resetting billing cap shared by all three pilot models."""
from __future__ import annotations

import json
import math

from .budget import cost
from .providers import OpenRouterProvider, ProviderError, urllib_transport

VENDORS = ("openai", "anthropic", "x-ai", "google")


def _positive(value) -> bool:
    return type(value) in (int, float) and 0 < value and math.isfinite(value)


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
        if (not isinstance(data, dict) or data.get("label") != self.label
                or not _positive(data.get("limit")) or data["limit"] > self.cap
                or "limit_reset" not in data or data["limit_reset"] is not None
                or not _positive(data.get("limit_remaining"))
                or data["limit_remaining"] > data["limit"]
                or data.get("is_provisioning_key") is True or data.get("is_management_key") is True
                or data.get("include_byok_in_limit") is not True):
            raise ProviderError("dedicated non-resetting OpenRouter cap could not be verified")
        return data["limit_remaining"]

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
    cap = budget.policy.total_usd
    vendors = {model.split("/", 1)[0] for model in models if "/" in model}
    if not key or not (label or "").startswith("ledgerslab-pilot-"):
        raise ProviderError("dedicated Ledger’s Lab OpenRouter key and label are required")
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
