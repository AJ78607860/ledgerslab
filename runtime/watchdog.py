"""Watchdog: tell a person when the agent factory stops, stalls or waits.

The 13 December 2026 outage showed the gap: GitHub Actions was locked for a
billing problem, every run failed before starting, and nothing reached a
person for days. The watchdog closes that gap. It reads GitHub (read-only)
and posts alerts to a webhook outside GitHub (a Slack incoming webhook).

It is meant to run *outside* GitHub Actions, for example as a Render cron job
every 15 minutes, so a locked or broken Actions account cannot silence it:

    python -m runtime watchdog --repo AJ78607860/ledgerslab

Checks (each a fixed, explainable rule; unknown is reported as unknown):

- ``actions-failing`` (critical): ``failure_streak`` or more ``ledgerslab``
  runs in a row have failed (the 13 December billing lock failed every run
  before it started). A missed hourly schedule alone is not alerted, because
  GitHub's schedule is best effort; ready tasks nobody picks up are.
- ``run-stuck`` (critical): a run of any workflow still queued or in progress
  after ``stuck_minutes``. Agent jobs time out at 55 minutes, so anything
  older is stuck (for example queued with no runner).
- ``queue-empty`` (warning): no eligible agent task for ``empty_hours``. The
  factory is idle because nothing is queued.
- ``not-picked-up`` (warning): an eligible task untouched for
  ``pickup_hours``. Sweeps are not reaching it.
- ``needs-human`` (decision): an open issue labelled ``needs-human``.
- ``daily`` (ok): once a day a short all-clear, so silence itself means the
  watchdog has stopped.

The watchdog keeps no state, so it runs on hosts without a disk. Each rule
knows since when its condition has held; an alert is sent in the one
``interval`` window after it first crosses its threshold, then again every
``repeat_hours`` while it lasts. It never writes to GitHub, never changes
controls and never spends model budget.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .autonomous import DEPENDENCY, why_ineligible
from .providers import urllib_transport

API = "https://api.github.com"
WORKFLOW = "ledgerslab.yml"
SEVERITY_ORDER = {"critical": 0, "warning": 1, "decision": 2, "ok": 3}
ICON = {"critical": "🔴", "warning": "🟠", "decision": "🟡", "ok": "🟢"}


@dataclass(frozen=True)
class Thresholds:
    interval_minutes: float = 15      # how often the watchdog runs
    failure_streak: int = 2           # failed agent-workflow runs in a row
    stuck_minutes: float = 75         # agent jobs time out at 55 minutes
    empty_hours: float = 6
    pickup_hours: float = 3
    repeat_hours: float = 12
    decision_repeat_hours: float = 24
    daily_hour_utc: int = 8


@dataclass
class Alert:
    key: str
    severity: str
    text: str
    url: str | None = None


@dataclass
class Facts:
    """Everything the rules need, read from GitHub in one pass."""
    now: float
    runs: list[dict] = field(default_factory=list)          # ledgerslab.yml runs, newest first
    active_runs: list[dict] = field(default_factory=list)   # queued or in progress, any workflow
    open_issues: list[dict] = field(default_factory=list)
    last_task_closed_at: float | None = None
    trusted: set[int] = field(default_factory=set)
    failure_notes: list[str] = field(default_factory=list)  # annotations of the newest failed run


def ts(value) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def due(age_s: float, threshold_s: float, interval_s: float, repeat_s: float) -> bool:
    """True in the one run window after the threshold and every repeat after."""
    if age_s < threshold_s:
        return False
    return (age_s - threshold_s) % repeat_s < interval_s


def _hours(seconds: float) -> str:
    hours = seconds / 3600
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days"


# Investigation: known causes, read from the failed jobs' own messages, each
# with what it means and what a person should do. Unknown causes are quoted.
CAUSES = [
    (re.compile(r"main must require the trusted GitHub Actions checks", re.I),
     "Branch protection on `main` no longer requires the `tests` check, so the agents refuse "
     "to start (a safe stop: no model spend).",
     "In GitHub, Settings → Rules → the `main` ruleset, add the required status check "
     "`tests` from GitHub Actions."),
    (re.compile(r"billing|spending limit|account is locked|payment", re.I),
     "GitHub Actions is blocked for billing, so no job can start.",
     "Fix billing in GitHub → Settings → Billing and plans."),
    (re.compile(r"weekly budget|budget (?:reached|exhausted|refused)|over budget", re.I),
     "The weekly AI budget is used up, so the agents stopped before spending more.",
     "Raise the weekly budget in JARVIS → Settings → Controls, or wait for the new week."),
    (re.compile(r"kill switch|paused by the control", re.I),
     "The kill switch or a pause in the Control Centre is on.",
     "Switch it off in JARVIS → Settings → Controls if the pause is no longer needed."),
    (re.compile(r"openrouter|rate limit|\b429\b|provider (?:error|unavailable)", re.I),
     "The AI provider refused or limited the calls.",
     "Check the provider's status and the key's limit; the run retries on the next sweep."),
    (re.compile(r"timed out|timeout|exceeded the maximum execution time", re.I),
     "A job ran past its time limit (55 minutes) and was stopped.",
     "Split the task into smaller ones, or see docs on long-running agents."),
]


def diagnose(notes: list[str]) -> tuple[str, str] | None:
    """What went wrong and what to do, from the failed jobs' messages."""
    for note in notes:
        for pattern, cause, fix in CAUSES:
            if pattern.search(note):
                return cause, fix
    useful = [n for n in notes if not re.fullmatch(r"Process completed with exit code \d+\.?", n.strip())]
    if useful:
        return f"Cause not recognised. First message: “{useful[0][:200]}”.", "Open the run to investigate."
    return None


def evaluate(f: Facts, t: Thresholds = Thresholds()) -> list[Alert]:
    interval = t.interval_minutes * 60
    repeat = t.repeat_hours * 3600
    alerts: list[Alert] = []

    # actions-failing: consecutive failed runs of the agent workflow. Skipped
    # and cancelled runs (concurrency) are neither success nor failure.
    real = [r for r in f.runs if r.get("status") == "completed"
            and r.get("conclusion") not in ("skipped", "cancelled", None)]
    streak = []
    for r in real:
        if r.get("conclusion") == "success":
            break
        streak.append(r)
    ok = [r for r in real if r.get("conclusion") == "success"]
    last_ok = ts(ok[0].get("updated_at")) if ok else None
    if len(streak) >= t.failure_streak:
        since = ts(streak[-1].get("created_at")) or ts(streak[-1].get("updated_at"))
        if since is not None and due(f.now - since, 0, interval, repeat):
            last = f"{_hours(f.now - last_ok)} ago" if last_ok is not None else "unknown"
            more = "+" if len(streak) == len(real) else ""
            found = diagnose(f.failure_notes)
            why = (f" Why: {found[0]} What to do: {found[1]}" if found
                   else " Why: unknown (the failed jobs left no message). Check GitHub Actions billing and the workflow.")
            alerts.append(Alert("actions-failing", "critical",
                                f"{len(streak)}{more} `ledgerslab` runs in a row have failed "
                                f"(newest: {streak[0].get('conclusion')}; last success {last}).{why}",
                                streak[0].get("html_url")))

    # run-stuck: queued or in progress far longer than any job may run.
    for run in f.active_runs:
        started = ts(run.get("run_started_at")) or ts(run.get("created_at"))
        if started is None:
            continue
        if due(f.now - started, t.stuck_minutes * 60, interval, repeat):
            alerts.append(Alert(f"run-stuck:{run.get('id')}", "critical",
                                f"`{run.get('name')}` run has been {run.get('status')} for "
                                f"{_hours(f.now - started)}.", run.get("html_url")))

    # queue-empty and not-picked-up.
    eligible = [i for i in f.open_issues
                if why_ineligible(i, f.trusted) is None and not DEPENDENCY.search(i.get("body") or "")]
    if not eligible:
        since = f.last_task_closed_at
        if since is None:
            if f.now % repeat < interval:
                alerts.append(Alert("queue-empty", "warning",
                                    "No agent task is queued (`agent-task` + `ready`), and the "
                                    "last finished task is unknown. The agents are idle."))
        elif due(f.now - since, t.empty_hours * 3600, interval, repeat):
            alerts.append(Alert("queue-empty", "warning",
                                f"No agent task has been queued for {_hours(f.now - since)}. "
                                "The agents are idle: label issues `agent-task` and `ready`."))
    for issue in eligible:
        updated = ts(issue.get("updated_at"))
        if updated is not None and due(f.now - updated, t.pickup_hours * 3600, interval, repeat):
            alerts.append(Alert(f"not-picked-up:{issue.get('number')}", "warning",
                                f"Task #{issue.get('number')} is ready but untouched for "
                                f"{_hours(f.now - updated)}: {issue.get('title')}",
                                issue.get("html_url")))

    # needs-human: decisions waiting for a person.
    for issue in f.open_issues:
        names = {lab.get("name") for lab in issue.get("labels") or [] if isinstance(lab, dict)}
        if "needs-human" not in names or "pull_request" in issue:
            continue
        updated = ts(issue.get("updated_at"))
        if updated is not None and due(f.now - updated, 0, interval, t.decision_repeat_hours * 3600):
            alerts.append(Alert(f"needs-human:{issue.get('number')}", "decision",
                                f"#{issue.get('number')} needs your decision: {issue.get('title')}",
                                issue.get("html_url")))

    # daily all-clear (dead-man's switch for the watchdog itself).
    day_s = f.now % 86400
    if not alerts and 0 <= day_s - t.daily_hour_utc * 3600 < interval:
        last = _hours(f.now - last_ok) + " ago" if last_ok is not None else "unknown"
        alerts.append(Alert("daily", "ok",
                            f"Watchdog OK. Eligible tasks: {len(eligible)}. "
                            f"Last successful sweep: {last}."))
    return sorted(alerts, key=lambda a: (SEVERITY_ORDER[a.severity], a.key))


# -- reading GitHub ------------------------------------------------------

class GitHubReader:
    def __init__(self, repo: str, token: str | None, transport=urllib_transport, base: str = API):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
            raise ValueError("repo must be owner/name")
        self.repo, self.token, self.transport, self.base = repo, token, transport, base

    def get(self, path: str):
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "ledgerslab-watchdog",
                   "X-GitHub-Api-Version": "2022-11-28"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        status, body = self.transport("GET", f"{self.base}/repos/{self.repo}{path}", headers, None, 30)
        if status != 200:
            raise RuntimeError(f"GitHub GET {path.split('?')[0]} returned {status}")
        return json.loads(body or b"null")

    def facts(self, now: float, trusted: set[int]) -> Facts:
        runs = self.get(f"/actions/workflows/{WORKFLOW}/runs?per_page=100").get("workflow_runs") or []
        active = []
        for status in ("queued", "in_progress"):
            active += self.get(f"/actions/runs?status={status}&per_page=100").get("workflow_runs") or []
        issues = [i for i in self.get("/issues?state=open&per_page=100") if "pull_request" not in i]
        closed = self.get("/issues?state=closed&labels=agent-task&sort=updated&direction=desc&per_page=30")
        closed_at = [ts(i.get("closed_at")) for i in closed if "pull_request" not in i]
        closed_at = [c for c in closed_at if c is not None]
        return Facts(now=now, runs=runs, active_runs=active, open_issues=issues,
                     last_task_closed_at=max(closed_at) if closed_at else None, trusted=trusted,
                     failure_notes=self.failure_notes(runs))

    def failure_notes(self, runs: list[dict]) -> list[str]:
        """The messages the newest failed run's failed jobs left (read-only;
        best effort: an unreadable run gives no notes, never an error)."""
        failed = next((r for r in runs if r.get("conclusion") == "failure"), None)
        if not failed:
            return []
        notes: list[str] = []
        try:
            jobs = self.get(f"/actions/runs/{int(failed['id'])}/jobs?per_page=30").get("jobs") or []
            for job in [j for j in jobs if j.get("conclusion") == "failure"][:3]:
                for a in self.get(f"/check-runs/{int(job['id'])}/annotations") or []:
                    msg = str(a.get("message") or "").strip()
                    if msg and msg not in notes:
                        notes.append(msg[:300])
        except Exception:
            return notes
        return notes


# -- notifying -----------------------------------------------------------

def message(repo: str, alerts: list[Alert]) -> str:
    lines = [f"*Ledger's Lab watchdog* ({repo})"]
    for a in alerts:
        link = f" <{a.url}|open>" if a.url else ""
        lines.append(f"{ICON[a.severity]} {a.text}{link}")
    return "\n".join(lines)


def send(webhook: str, text: str, transport=urllib_transport) -> None:
    if not webhook.startswith("https://"):
        raise ValueError("the alert webhook must be an https:// URL")
    status, _ = transport("POST", webhook, {"Content-Type": "application/json"},
                          json.dumps({"text": text}).encode(), 30)
    if not 200 <= status < 300:
        # Never echo the webhook URL: it is a credential.
        raise RuntimeError(f"alert webhook returned {status}")


def _ids(raw: str) -> set[int]:
    return {int(x) for x in re.findall(r"\d+", raw or "")}


def run(repo: str, env=os.environ, transport=urllib_transport, now: float | None = None,
        dry_run: bool = False, out=sys.stdout) -> int:
    """One watchdog pass. Exit 0 when all is well or alerts were delivered."""
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    t = Thresholds(interval_minutes=float(env.get("LEDGERSLAB_WATCHDOG_INTERVAL_MIN") or 15))
    trusted = _ids(env.get("LEDGERSLAB_WATCHDOG_TRUSTED_IDS")
                   or env.get("LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS") or "")
    token = env.get("LEDGERSLAB_WATCHDOG_TOKEN") or env.get("LEDGERSLAB_TOWER_TOKEN")
    webhook = env.get("LEDGERSLAB_ALERT_WEBHOOK") or ""
    try:
        facts = GitHubReader(repo, token, transport).facts(now, trusted)
        alerts = evaluate(facts, t)
    except Exception as exc:  # GitHub unreachable is itself worth an alert
        alerts = [Alert("watchdog-error", "critical",
                        f"The watchdog could not read GitHub: {type(exc).__name__}: {exc}")]
    if not alerts:
        print("watchdog: nothing to report", file=out)
        return 0
    text = message(repo, alerts)
    print(text, file=out)
    if dry_run:
        return 0
    if not webhook:
        print("watchdog: LEDGERSLAB_ALERT_WEBHOOK is not set; alerts were not delivered", file=out)
        return 1
    try:
        send(webhook, text, transport)
    except Exception as exc:
        print(f"watchdog: delivery failed: {exc}", file=out)
        return 1
    return 0
