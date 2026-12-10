"""Read aggregate usage from a completed pilot workflow's public report."""
from __future__ import annotations

import json
import re
from datetime import datetime
from urllib.parse import quote

from .github_app import AppAuthError

_FIELD = re.compile(r"(?:^|; )([a-z_.]+)=")


def caliber_pilot_usage(reader, repository: str, run_id: str) -> dict | None:
    if not re.fullmatch(r"[1-9][0-9]{0,19}", run_id):
        return None
    base = "/repos/" + quote(repository, safe="/")
    try:
        run = reader.get(f"{base}/actions/runs/{run_id}")
        if run.get("name") != "caliber-agent" or run.get("status") != "completed":
            return None
        jobs = reader.get(f"{base}/actions/runs/{run_id}/jobs")["jobs"]
        job = next(job for job in jobs if job["name"] == "advance")
        job_id = int(job["id"])
        annotations = reader.get(f"{base}/check-runs/{job_id}/annotations")
        message = next(a["message"] for a in annotations if a.get("title") == "report")
        fields = {}
        for match in _FIELD.finditer(message):
            try:
                fields[match[1]], _ = json.JSONDecoder().raw_decode(message[match.end():])
            except ValueError:
                continue
        models = fields.get("usage.models") or []
        if not models:
            return None
        # This report is cumulative. The window and its totals are never added
        # to the local invocation ledger, which may contain the same calls.
        models = [{key: model.get(key) for key in
                   ("provider", "model", "calls", "input_tokens", "output_tokens",
                    "estimated_usd", "unpriced_calls", "first_day", "last_day")}
                  for model in models]
        events = fields.get("agent_events") or []
        event = events[-1] if events else {}
        start = datetime.fromisoformat(job["started_at"])
        end = datetime.fromisoformat(job["completed_at"])
        return {
            "url": f"https://github.com/{repository}/actions/runs/{run_id}/job/{job_id}",
            "calls": fields.get("usage.total_calls"),
            "input_tokens": _total(models, "input_tokens"),
            "output_tokens": _total(models, "output_tokens"),
            "estimated_usd": fields.get("usage.total_estimated_usd"),
            "model": ", ".join(str(model["model"]) for model in models),
            "outcome": event.get("status"),
            "tests_passed": event.get("tests_passed"),
            "duration_seconds": (end - start).total_seconds(),
            "completed_at": job["completed_at"],
        }
    except (AppAuthError, StopIteration, KeyError, TypeError, ValueError, OSError):
        return None


def _total(models, field):
    counts = [model.get(field) for model in models]
    # Older reports coalesce unknown counts to zero; never present those as
    # observed zero measurements.
    return sum(counts) if counts and all(type(n) is int and n > 0 for n in counts) else None
