"""Agent economics: where the money went, from the signed journals.

    python -m runtime economics --issues 128,129,130
    python -m runtime economics --recent 30

Reads each task's signed stage records (verified with the handover key, any
task digest, main lane only) and reports spend by stage, vendor and model:
calls, tokens (input, cached, reasoning, output), unreadable replies, failed
attempts and their cost (waste), and per task. Unknown stays unknown: a
record from before per-stage numbers were signed counts its dollars but not
its tokens, and the report says how many such records there were.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json

from .handover import ENVELOPE
from .policy import STAGE_ORDER, broken_model

SETTLED = {"passed", "failed", "rejected", "broken", "inconclusive"}
TOKENS = ("calls", "input", "cached", "cache_write", "reasoning", "output", "unreadable", "steps")


def read_records(gh, issue: int, login: str, secret: bytes) -> list[dict]:
    """Verified main-lane records of one task, oldest first, whatever its digest."""
    context_repo = gh.repo.lower()
    mac = lambda payload: hmac.new(secret, b"ledgerslab-pilot-v1\0" + payload,  # noqa: E731
                                   "sha256").hexdigest()
    records = []
    for page in range(1, 11):
        comments = gh.get(f"{gh.base}/issues/{issue}/comments?per_page=100&page={page}")
        for comment in comments:
            if (comment.get("user") or {}).get("login") != login:
                continue
            match = ENVELOPE.fullmatch(comment.get("body") or "")
            if not match:
                continue
            encoded, signature = match.groups()
            try:
                payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            except binascii.Error:
                continue
            if not hmac.compare_digest(signature, mac(payload)):
                continue
            data = json.loads(payload)
            if data.get("repo") == context_repo and data.get("issue") == issue \
                    and data.get("lane") is None:
                records.append(data)
        if len(comments) < 100:
            break
    return records


def _usd(record: dict) -> float:
    try:
        value = float(record.get("usd") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if value >= 0 else 0.0


def _bucket() -> dict:
    return {"usd": 0.0, "attempts": 0, "failed": 0, "failed_usd": 0.0, "measured": 0,
            **{k: 0 for k in TOKENS}}


def _add(bucket: dict, record: dict) -> None:
    usd = _usd(record)
    bucket["usd"] += usd
    bucket["attempts"] += 1
    if record.get("action") == "failed":
        bucket["failed"] += 1
        bucket["failed_usd"] += usd
    econ = record.get("econ")
    if isinstance(econ, dict):
        bucket["measured"] += 1
        for key in TOKENS:
            value = econ.get(key)
            if isinstance(value, (int, float)) and value >= 0:
                bucket[key] += int(value)


def _finish(bucket: dict) -> dict:
    out = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in bucket.items()}
    measured = bucket["measured"]
    if not measured:
        # Unknown is not zero: no token numbers were signed for these records.
        for key in TOKENS:
            out[key] = None
    out["cached_share"] = (round(bucket["cached"] / bucket["input"], 3)
                           if measured and bucket["input"] else None)
    return out


def summarise(tasks: dict[int, list[dict]]) -> dict:
    """Spend by stage, vendor, model and task, and the share wasted on failed
    attempts (those whose model stopped working are counted separately)."""
    stages = {s: _bucket() for s in STAGE_ORDER}
    vendors: dict[str, dict] = {}
    models: dict[str, dict] = {}
    per_task = {}
    total = _bucket()
    broken_usd = 0.0
    for issue, records in sorted(tasks.items()):
        task = _bucket()
        last = None
        for r in records:
            if r.get("action") not in SETTLED or r.get("stage") not in STAGE_ORDER:
                continue
            last = r
            for bucket in (total, task, stages[r["stage"]],
                           vendors.setdefault(str(r.get("vendor") or "unknown"), _bucket())):
                _add(bucket, r)
            for model in ((r.get("econ") or {}).get("models") or ["unknown"])[:1]:
                _add(models.setdefault(str(model), _bucket()), r)
            if r.get("action") == "failed" and broken_model(r.get("reason")):
                broken_usd += _usd(r)
        per_task[str(issue)] = {**_finish(task),
                                "last": (f"{last.get('stage')}:{last.get('action')}"
                                         if last else None)}
    report = _finish(total)
    report["waste_share"] = (round(total["failed_usd"] / total["usd"], 3)
                             if total["usd"] else None)
    report["broken_model_usd"] = round(broken_usd, 4)
    return {"total": report,
            "stages": {s: _finish(b) for s, b in stages.items() if b["attempts"]},
            "vendors": {v: _finish(b) for v, b in sorted(vendors.items())},
            "models": {m: _finish(b) for m, b in sorted(models.items())},
            "tasks": per_task}
