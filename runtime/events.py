"""GitHub webhook authentication and event normalisation.

Payloads are untrusted data: only structural fields (numbers, labels, SHAs,
conclusions) are read. Free text is never interpreted as instructions.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field

from .store import DONE, READY, REVIEW1, Store

MAX_BODY = 5 * 1024 * 1024
READY_LABEL, HOLD_LABELS = "ready", {"hold", "needs-human"}
_CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b", re.I)


@dataclass(frozen=True)
class Event:
    """Provider-neutral event. ``kind`` is one of: task, head, hold, release,
    done, ci."""
    kind: str
    key: str | None = None
    sha: str | None = None
    stage: str | None = None
    name: str | None = None
    conclusion: str | None = None
    depends_on: tuple = field(default_factory=tuple)


def verify_signature(secret: bytes, body: bytes, signature: str | None) -> None:
    if not secret:
        raise ValueError("webhook secret required")
    if len(body) > MAX_BODY:
        raise PermissionError("payload too large")
    if not signature or not signature.startswith("sha256="):
        raise PermissionError("missing signature")
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise PermissionError("invalid signature")


def _labels(obj) -> set[str]:
    return {str(lbl.get("name", "")).lower() for lbl in (obj or {}).get("labels", [])}


def _depends(text: str | None) -> tuple:
    # "Depends on #12" lines declare dependencies between issues.
    found = re.findall(r"depends on #(\d+)", text or "", re.I)
    return tuple(sorted({f"issue#{n}" for n in found}))


def pr_key(pr: dict) -> str:
    """A PR that closes an issue shares that issue's task key."""
    m = _CLOSES.search(pr.get("body") or "")
    return f"issue#{m.group(1)}" if m else f"pr#{pr['number']}"


def normalise(event_type: str, payload: dict) -> list[Event]:
    action = payload.get("action")
    out: list[Event] = []
    if event_type == "issues":
        issue = payload["issue"]
        if "pull_request" in issue:
            return out
        key, labels = f"issue#{issue['number']}", _labels(issue)
        if action == "closed":
            out.append(Event("done", key))
        elif action in ("opened", "reopened", "labeled", "unlabeled", "edited"):
            if READY_LABEL in labels:
                out.append(Event("task", key, stage=READY, depends_on=_depends(issue.get("body"))))
            out.append(Event("hold" if labels & HOLD_LABELS else "release", key))
    elif event_type == "pull_request":
        pr = payload["pull_request"]
        key, sha = pr_key(pr), pr["head"]["sha"]
        if action == "closed":
            out.append(Event("done", key))
        elif pr.get("draft"):
            out.append(Event("head", key, sha=sha))
        elif action in ("opened", "reopened", "ready_for_review", "synchronize",
                        "labeled", "unlabeled", "edited"):
            out.append(Event("task", key, sha=sha, stage=REVIEW1))
            out.append(Event("head", key, sha=sha))
            out.append(Event("hold" if _labels(pr) & HOLD_LABELS else "release", key))
    elif event_type == "check_run" and action == "completed":
        run = payload["check_run"]
        out.append(Event("ci", sha=run["head_sha"], name=f"check:{run['name']}",
                         conclusion=run.get("conclusion") or "failure"))
    elif event_type == "workflow_run" and action == "completed":
        run = payload["workflow_run"]
        out.append(Event("ci", sha=run["head_sha"], name=f"workflow:{run['name']}",
                         conclusion=run.get("conclusion") or "failure"))
    elif event_type == "check_suite" and action == "completed":
        suite = payload["check_suite"]
        out.append(Event("ci", sha=suite["head_sha"], name="suite:%s" % suite.get("app", {}).get(
            "slug", "unknown"), conclusion=suite.get("conclusion") or "failure"))
    return out


def apply(store: Store, events: list[Event], actor: str = "event") -> None:
    """Apply normalised events idempotently. Safe to replay (reconciliation)."""
    for ev in events:
        if ev.kind == "task":
            store.upsert_task(ev.key, ev.stage, ev.sha, ev.depends_on, actor=actor)
        elif ev.kind == "head" and store.task(ev.key):
            store.set_head(ev.key, ev.sha, actor=actor)
        elif ev.kind == "hold" and store.task(ev.key) and not store.task(ev.key).held:
            store.set_hold(ev.key, True, actor=actor)
        elif ev.kind == "release" and store.task(ev.key) and store.task(ev.key).held:
            store.set_hold(ev.key, False, actor=actor)
        elif ev.kind == "done" and store.task(ev.key) and store.task(ev.key).stage != DONE:
            store.set_stage(ev.key, DONE, actor=actor)
        elif ev.kind == "ci":
            store.record_ci(ev.sha, ev.name, ev.conclusion, actor=actor)


class EventReceiver:
    """Authenticates deliveries, deduplicates them and wakes the dispatcher."""

    def __init__(self, store: Store, secret: bytes, wake=None, tenants=None, store_for=None):
        if not secret:
            raise ValueError("webhook secret required")
        self.store, self.secret, self.wake = store, secret, wake
        # Optional ``tenancy.TenantRegistry``: installation lifecycle events
        # connect, change or revoke customers, and repository events are
        # accepted only from an installation that authorised that repository
        # and applied to that tenant's own store (``store_for(installation,
        # repository)``), so issue numbers and commits never mix across
        # tenants or repositories. ``self.store`` then only deduplicates.
        if tenants is not None and store_for is None:
            raise ValueError("a per-tenant store is required with tenants")
        self.tenants, self.store_for = tenants, store_for

    def receive(self, delivery: str, event_type: str, body: bytes,
                signature: str | None) -> bool:
        verify_signature(self.secret, body, signature)
        if not delivery:
            raise ValueError("missing delivery id")
        if not self.store.record_delivery(delivery):
            return False
        payload = json.loads(body)
        if self.tenants is not None:
            if event_type in ("installation", "installation_repositories"):
                self.tenants.apply_webhook(event_type, payload)
                return True
            from .tenancy import TenantError
            iid = (payload.get("installation") or {}).get("id") or 0
            repo = (payload.get("repository") or {}).get("full_name") or ""
            try:
                tenant = self.tenants.authorise(iid, repo)
            except (TenantError, ValueError):
                return False
            apply(self.store_for(tenant.installation_id, repo.lower()),
                  normalise(event_type, payload))
        else:
            apply(self.store, normalise(event_type, payload))
        if self.wake:
            self.wake()
        return True


def reconcile(store: Store, open_issues: list[dict], open_prs: list[dict]) -> int:
    """Rebuild state from a listing of open items to recover missed events.
    Returns the number of tasks newly created."""
    before = len(store.tasks())
    for issue in open_issues:
        if "pull_request" not in issue:
            apply(store, normalise("issues", {"action": "opened", "issue": issue}), "reconcile")
    for pr in open_prs:
        apply(store, normalise("pull_request", {"action": "opened", "pull_request": pr}),
              "reconcile")
    return len(store.tasks()) - before
