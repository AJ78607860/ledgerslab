"""Continuous autonomous execution (Phase 1).

When Ledger's Lab is switched on, GitHub is the task queue. ``discover``
lists every eligible issue in priority order; the workflow then advances
each one with the existing three-vendor cycle (build, independent
improvement, independent verification, exact-head CI) without a manual
dispatch per task. New issues, finished CI and closed dependencies wake it;
when nothing is eligible it does nothing and costs nothing.

One control: the repository variable ``LEDGERSLAB`` (JSON). Missing keys fall
back to the existing pilot variables, so nothing has to be re-entered:

    {"on": true, "weekly_usd": 250, "parallel": "auto",
     "models": ["openai/...", "anthropic/...", "x-ai/..."],
     "trusted_ids": [218475713], "key_label": "..."}

``parallel`` is the most agent teams (three agents each) that may run at
once: ``"auto"`` (the default) lets the queue and the weekly budget decide, up
to 100 teams; a number from 1 to 100 caps it. The workforce scales between one
team and that ceiling (see ``workforce.py``). ``on`` is the switch. ``weekly_usd``
is the only budget figure; the
OpenRouter key's own limit must not exceed it and stays the hard outer cap,
so raising the figure here never raises what the provider will charge.
``agents_weekly_usd`` (optional; needed only for QA on the AJ LLM Layer) is the
fixed part of it the OpenRouter key may use; a key with a higher limit is refused.
Emergency stops are unchanged: ``LEDGERSLAB_STOP``, an open ``team:stop``
issue, the signed control issue, or ``"on": false``.
"""
from __future__ import annotations

import json
import os
import re

from .caliber import BLOCKED_LABELS, TASK_LABEL
from .handover import AUTHORS
from .workforce import MAX_TEAMS, task_budget

EXCLUDED_ISSUES = frozenset({8})
MAX_PARALLEL = MAX_TEAMS
AUTO = "auto"
DEFAULT_PARALLEL = AUTO
HANDOFF = "Signed independent QA and required CI passed at `{sha}`."
DEPENDENCY = re.compile(r"\bdepends on #(\d+)", re.I)


class SettingsError(ValueError):
    pass


def _ids(value) -> list[int]:
    if isinstance(value, list):
        items = value
    else:
        items = [part for part in re.split(r"[\s,]+", str(value or "")) if part]
    try:
        ids = sorted({int(item) for item in items})
    except (TypeError, ValueError):
        raise SettingsError("trusted_ids must be numeric GitHub user ids") from None
    if any(i <= 0 for i in ids):
        raise SettingsError("trusted_ids must be positive")
    return ids


def settings(env=os.environ) -> dict:
    """Resolve the single control, falling back to the existing variables."""
    raw = (env.get("LEDGERSLAB") or "").strip()
    try:
        control = json.loads(raw) if raw else {}
    except ValueError:
        raise SettingsError("LEDGERSLAB is not valid JSON") from None
    if not isinstance(control, dict):
        raise SettingsError("LEDGERSLAB must be a JSON object")
    unknown = set(control) - {"on", "weekly_usd", "agents_weekly_usd", "parallel", "models", "trusted_ids", "key_label"}
    if unknown:
        raise SettingsError("LEDGERSLAB has unknown keys: " + ", ".join(sorted(unknown)))

    weekly = control.get("weekly_usd")
    if weekly is None:
        legacy = (env.get("LEDGERSLAB_PILOT_BUDGET") or "").strip()
        try:
            weekly = json.loads(legacy).get("weekly_usd") if legacy else None
        except (ValueError, AttributeError):
            raise SettingsError("LEDGERSLAB_PILOT_BUDGET is not valid JSON") from None
    if weekly is not None and (type(weekly) not in (int, float) or not 0 < weekly < 1e6):
        raise SettingsError("weekly_usd must be a positive number")
    share = control.get("agents_weekly_usd")
    if share is not None and (type(share) not in (int, float) or weekly is None or not 0 <= share <= weekly):
        raise SettingsError("agents_weekly_usd must be a number from 0 to weekly_usd")

    models = control.get("models")
    if models is None:
        models = [m.strip() for m in (env.get("LEDGERSLAB_PILOT_MODELS") or "").split(",") if m.strip()]
    if not isinstance(models, list) or not all(isinstance(m, str) for m in models):
        raise SettingsError("models must be a list of model ids")

    # Default "auto": fully elastic. One team per eligible task, up to
    # MAX_PARALLEL, limited only by the queue and the weekly budget (the
    # founder's decision of 12 December 2026). A number caps it.
    parallel = control.get("parallel", DEFAULT_PARALLEL)
    if parallel == AUTO:
        parallel = MAX_PARALLEL
    elif type(parallel) is not int or not 1 <= parallel <= MAX_PARALLEL:
        raise SettingsError(f'parallel must be "auto" or a whole number from 1 to {MAX_PARALLEL}')
    on = control.get("on", False)
    if type(on) is not bool:
        raise SettingsError("on must be true or false")

    return {
        "on": on,
        "weekly_usd": weekly,
        "agents_weekly_usd": share,
        "parallel": parallel,
        "models": models,
        "trusted_ids": _ids(control.get("trusted_ids",
                                        env.get("LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS", ""))),
        "key_label": control.get("key_label") or env.get("LEDGERSLAB_PILOT_KEY_LABEL") or "",
    }


def apply(resolved: dict, env=os.environ) -> None:
    """Hand the resolved control to the existing pilot code, which reads these names."""
    if resolved["weekly_usd"] is not None:
        budget = {"weekly_usd": resolved["weekly_usd"]}
        if resolved.get("agents_weekly_usd") is not None:
            budget["agents_weekly_usd"] = resolved["agents_weekly_usd"]
        env["LEDGERSLAB_BUDGET"] = json.dumps(budget)
    env["LEDGERSLAB_PILOT_MODELS"] = ",".join(resolved["models"])
    env["LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS"] = ",".join(map(str, resolved["trusted_ids"]))
    env["LEDGERSLAB_PILOT_KEY_LABEL"] = resolved["key_label"]


def _labels(item: dict) -> set[str]:
    return {label.get("name") for label in item.get("labels") or [] if isinstance(label, dict)}


def _pages(gh, path: str, limit: int = 10) -> list[dict]:
    items = []
    for page in range(1, limit + 1):
        batch = gh.get(f"{gh.base}{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        items += batch
        if len(batch) < 100:
            break
    return items


def why_ineligible(issue: dict, trusted: set[int]) -> str | None:
    """A fixed reason string, or None when the issue may be worked on."""
    labels = _labels(issue)
    user = issue.get("user") or {}
    if "pull_request" in issue:
        return "pull request"
    if issue.get("state") != "open":
        return "closed"
    if not {TASK_LABEL, "ready"} <= labels:
        return "not labelled agent-task and ready"
    if labels & BLOCKED_LABELS:
        return "held"
    if issue.get("number") in EXCLUDED_ISSUES:
        return "excluded"
    if (user.get("type") != "User" or user.get("id") not in trusted
            or issue.get("author_association") not in AUTHORS):
        return "author not trusted"
    if len(issue.get("body") or "") > 8000:
        return "description too long"
    return None


def closed_by_its_bot(gh, pr: dict) -> bool:
    author = pr.get("user") or {}
    if author.get("type") != "Bot" or pr.get("merged_at"):
        return False
    closed = [e for e in _pages(gh, f"/issues/{pr['number']}/events")
              if e.get("event") == "closed"]
    return bool(closed) and (closed[-1].get("actor") or {}).get("login") == author.get("login")


def paused_by_runtime(gh, issue: dict) -> bool:
    """Held only by a ``needs-human`` label that a bot applied, with a pause
    comment from before automatic recovery existed (no ``ll-pause`` mark).
    The work job re-checks this against the App's login and signed journal."""
    if _labels(issue) & BLOCKED_LABELS != {"needs-human"}:
        return False
    labelled = [e for e in _pages(gh, f"/issues/{issue['number']}/events")
                if e.get("event") == "labeled"
                and (e.get("label") or {}).get("name") == "needs-human"]
    actor = (labelled[-1].get("actor") or {}) if labelled else {}
    if actor.get("type") != "Bot":
        return False
    pauses = [c.get("body") or "" for c in _pages(gh, f"/issues/{issue['number']}/comments")
              if (c.get("user") or {}).get("login") == actor.get("login")
              and ((c.get("body") or "").startswith("Ledger's Lab paused this task")
                   or "<!-- ll-pause" in (c.get("body") or ""))]
    return bool(pauses) and "<!-- ll-pause" not in pauses[-1]


def agent_pr_state(gh, number: int) -> str | None:
    """None (no PR yet or work in progress), or a reason to leave it alone."""
    owner = gh.repo.split("/")[0]
    prs = gh.get(f"{gh.base}/pulls?state=all&head={owner}:agent/issue-{number}&per_page=10")
    open_prs = [p for p in prs if p.get("state") == "open"]
    if not open_prs:
        if any(p.get("merged_at") for p in prs):
            return "merged"
        # A PR the App closed itself (a recruited builder's fresh start) is not
        # a maintainer's decision; the work job checks it against the journal.
        maintained = [p for p in prs if not closed_by_its_bot(gh, p)]
        return "PR closed by a maintainer" if maintained else None
    pr = open_prs[0]
    author = (pr.get("user") or {}).get("login")
    text = HANDOFF.format(sha=pr["head"]["sha"])
    comments = _pages(gh, f"/issues/{pr['number']}/comments")
    if any((c.get("user") or {}).get("login") == author and text in (c.get("body") or "")
           for c in comments):
        return "awaiting human approval"
    return None


def merged_agent_pr(gh, issue: dict, trusted: set[int]) -> dict | None:
    """The merged agent PR of an open, trusted agent task, whoever merged it."""
    user = issue.get("user") or {}
    if ("pull_request" in issue or issue.get("state") != "open"
            or TASK_LABEL not in _labels(issue) or user.get("type") != "User"
            or user.get("id") not in trusted or issue.get("author_association") not in AUTHORS):
        return None
    owner = gh.repo.split("/")[0]
    prs = gh.get(f"{gh.base}/pulls?state=closed&head={owner}:agent/issue-{issue['number']}"
                  "&per_page=10")
    merged = [p for p in prs if p.get("merged_at")
              and (p.get("base") or {}).get("ref") in ("staging", "main")]
    if not merged:
        return None
    # A person reopening the task after the merge (say the change was reverted
    # or found wrong) is a decision: never close it again over their head.
    reopened = [e.get("created_at") or "" for e in _pages(gh, f"/issues/{issue['number']}/events")
                if e.get("event") == "reopened"]
    latest = max(merged, key=lambda p: p["merged_at"])
    return None if reopened and max(reopened) >= latest["merged_at"] else latest


def finalise(gh, issue: dict, trusted: set[int]) -> int | None:
    """When a task's agent PR has been merged (by the runtime or by a person),
    close the issue as completed and clear ``needs-human``. Returns the PR."""
    pr = merged_agent_pr(gh, issue, trusted)
    if pr is None:
        return None
    number = issue["number"]
    if "needs-human" in _labels(issue):
        gh.write("DELETE", f"/issues/{number}/labels/needs-human", {})
    merged_by = ((pr.get("merged_by") or {}).get("login") or "a maintainer").replace("@", "")
    gh.write("POST", f"/issues/{number}/comments", {"body": (
        f"Its agent PR #{pr['number']} was merged into `{pr['base']['ref']}` by `{merged_by}`, "
        "so Ledger's Lab closed this task as completed.")})
    gh.write("PATCH", f"/issues/{number}", {"state": "closed", "state_reason": "completed"})
    return pr["number"]


def discover(gh, trusted: set[int], stopped: bool = False) -> dict:
    """Eligible issues in priority order: `priority` label first, then oldest."""
    if stopped:
        return {"tasks": [], "stopped": True}
    issues = _pages(gh, f"/issues?state=open&labels={TASK_LABEL}")
    if any("pull_request" not in i for i in _pages(gh, "/issues?state=open&labels=team:stop")):
        return {"tasks": [], "stopped": True}
    closed: dict[int, bool] = {}

    def done(number: int) -> bool:
        if number not in closed:
            dep = gh.get(f"{gh.base}/issues/{number}")
            closed[number] = dep.get("state") == "closed" and dep.get("state_reason") == "completed"
        return closed[number]

    tasks, skipped, budgets, recovering = [], {}, {}, []
    for issue in sorted(issues, key=lambda i: ("priority" not in _labels(i), i["number"])):
        number = issue["number"]
        if merged_agent_pr(gh, issue, trusted):
            # Merged by anyone, even while held: the work job only closes it.
            tasks.append(number)
            budgets[str(number)] = 0.0
            continue
        reason = why_ineligible(issue, trusted)
        if reason == "held" and paused_by_runtime(gh, issue):
            reason = why_ineligible({**issue, "labels": [
                label for label in issue.get("labels") or []
                if (label or {}).get("name") != "needs-human"]}, trusted)
            if reason is None:
                recovering.append(number)
        if reason is None:
            deps = sorted({int(n) for n in DEPENDENCY.findall(issue.get("body") or "")})
            if not all(done(n) for n in deps):
                reason = "waiting on a dependency"
        if reason is None:
            reason = agent_pr_state(gh, number)
        if reason is None:
            tasks.append(number)
            budgets[str(number)] = task_budget(issue)
        elif reason != "pull request":
            skipped[str(number)] = reason
    return {"tasks": tasks, "skipped": skipped, "budgets": budgets, "recovering": recovering,
            "stopped": False}
