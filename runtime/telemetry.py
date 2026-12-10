"""Runtime telemetry. Capture numeric provider usage without prompt or tool payloads."""
from __future__ import annotations

import math
from contextvars import ContextVar

# GenAI attribute mappings are pinned to the v1.37.0 conventions.
GENAI_SCHEMA = "https://opentelemetry.io/schemas/1.37.0"
WORKER_RUN_ID: ContextVar[int | None] = ContextVar("worker_run_id", default=None)
USAGE_FIELDS = {
    "prompt_tokens", "completion_tokens", "total_tokens", "input_tokens", "output_tokens",
    "cache_creation_input_tokens", "cache_read_input_tokens", "cached_tokens",
    "reasoning_tokens", "audio_tokens", "accepted_prediction_tokens",
    "rejected_prediction_tokens", "cost", "server_tool_use", "web_search_requests",
    "prompt_tokens_details", "completion_tokens_details",
}


def numeric_usage(usage: dict) -> dict:
    if not isinstance(usage, dict):
        return {}
    result = {}
    for key in USAGE_FIELDS & usage.keys():
        val = usage[key]
        if isinstance(val, dict):
            result[key] = numeric_usage(val)
        elif type(val) in (int, float) and val >= 0 and math.isfinite(val):
            result[key] = val
    return result
