"""Watchdog: tell a person when the agent factory stops, stalls or waits, and why.

The 13 December 2026 outage showed the gap: GitHub Actions was locked for a
billing problem, every run failed before starting, and nothing reached a
person for days. On 18 December every run refused to start again (the `main`
ruleset had lost its required check) and again nobody heard. The watchdog
closes that gap. It reads GitHub (read-only) and sends alerts outside GitHub:
by email (SMTP over TLS), to a Slack incoming webhook, or both.

It is meant to run *outside* GitHub Actions, for example as a Render cron job
every 15 minutes, so a locked or broken Actions account cannot silence it:

    python -m runtime watchdog --repo LedgersLabAI/ledgerslab

Checks (each a fixed, explainable rule; unknown is reported as unknown):

- ``actions-failing`` (critical): ``failure_streak`` or more ``ledgerslab``
  runs in a row have failed. The alert says *why* and *what to do*, read from
  the failed jobs' own messages (``CAUSES``); an unknown cause is quoted.
- ``run-stuck`` (critical): a run of any workflow still queued, waiting,
  pending or in progress after ``stuck_minutes`` (agent jobs stop at 55).
- ``queue-empty`` (warning): no eligible agent task for ``empty_hours``.
- ``not-picked-up`` (warning): an eligible task untouched for ``pickup_hours``.
- ``needs-human`` (decision): an open issue labelled ``needs-human``.
- ``watchdog-config`` (warning): no trusted author ids or no token, so the
  task rules cannot be trusted; said once a day instead of guessing.
- ``daily`` (ok): once a day a short all-clear, only when nothing at all is
  wrong, so silence itself means the watchdog has stopped.

The watchdog keeps no state, so it runs on hosts without a disk. Each rule
knows since when its condition has held (for a failing streak: since the run
that made it a streak); an alert is sent in the one ``interval`` window after
that, then every ``repeat_hours`` while it lasts. A watchdog run that is
skipped or late by more than one interval can miss that window; the next
repeat, or the daily message, still reports it. It never writes to GitHub,
never changes controls and never spends model budget.
"""
from __future__ import annotations

import json
import os
import re
import smtplib
import ssl
import sys
import unicodedata
from email.message import EmailMessage
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .autonomous import DEPENDENCY, why_ineligible
from .providers import urllib_transport

API = "https://api.github.com"
WORKFLOW = "ledgerslab.yml"
SEVERITY_ORDER = {"critical": 0, "warning": 1, "decision": 2, "ok": 3}
ICON = {"critical": "🔴", "warning": "🟠", "decision": "🟡", "ok": "🟢"}
FAILED = ("failure", "startup_failure", "timed_out")
ACTIVE = ("queued", "waiting", "pending", "requested", "in_progress")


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
    active_runs: list[dict] = field(default_factory=list)   # queued/in progress, any workflow
    open_issues: list[dict] = field(default_factory=list)
    last_task_closed_at: float | None = None
    trusted: set[int] = field(default_factory=set)
    failure_notes: list[str] | None = field(default_factory=list)  # None: could not read them
    has_token: bool = True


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
# Patterns are specific phrases GitHub or this runtime writes, so a test named
# "test_payment_run" or "line 429" does not misfire.
CAUSES = [
    (re.compile(r"main must require the trusted GitHub Actions checks", re.I),
     "Branch protection on `main` no longer requires the `tests` check, so the agents refuse "
     "to start (a safe stop: no model spend).",
     "In GitHub, Settings → Rules → the `main` ruleset, add the required status check "
     "`tests` from GitHub Actions."),
    (re.compile(r"account is locked due to a billing issue|recent account payments have failed|"
                r"spending limit (?:has been|was|is) (?:reached|exceeded)", re.I),
     "GitHub Actions is blocked for billing, so no job can start.",
     "Fix billing in GitHub → Settings → Billing and plans."),
    (re.compile(r"weekly budget (?:reached|exhausted|is used)|budget refused|over (?:the )?budget", re.I),
     "The weekly AI budget is used up, so the agents stopped before spending more.",
     "Raise the weekly budget in Quadrahelm → Settings → Controls, or wait for the new week."),
    (re.compile(r"kill switch (?:is )?(?:on|engaged|active)|paused by the control centre", re.I),
     "The kill switch or a pause in the Control Centre is on.",
     "Switch it off in Quadrahelm → Settings → Controls if the pause is no longer needed."),
    (re.compile(r"openrouter (?:returned|error|refused)|rate[ -]limit(?:ed)?\b|"
                r"(?:HTTP|status|returned)\s*429\b|provider (?:error|unavailable)", re.I),
     "The AI provider refused or limited the calls.",
     "Check the provider's status and the key's limit; the next sweep retries."),
    (re.compile(r"exceeded the maximum execution time|job (?:has )?timed out|timed out after \d+", re.I),
     "A job ran past its time limit (55 minutes) and was stopped.",
     "Split the task into smaller ones; long-running agents are planned off GitHub Actions."),
]


def diagnose(notes: list[str] | None) -> tuple[str, str] | None:
    """What went wrong and what to do, from the failed jobs' messages."""
    if notes is None:
        return ("The failed run's messages could not be read.",
                "Open the run, and check the watchdog token can read Actions and Checks.")
    for note in notes:
        for pattern, cause, fix in CAUSES:
            if pattern.search(note):
                return cause, fix
    useful = [n for n in notes if not re.fullmatch(r"Process completed with exit code \d+\.?", n.strip())]
    if useful:
        return f"Cause not recognised. First message: “{useful[0][:200]}”.", "Open the run to investigate."
    return None


# The title of a run that only shows pull request status (run-name in
# .github/workflows/ledgerslab.yml). It does no agent work.
STATUS_RUN = "QA status only"


def _streak(runs: list[dict]) -> list[dict]:
    """The current run of failures, newest first. Skipped and cancelled runs
    (concurrency) are neither success nor failure, and a run that only shows
    pull request status says nothing about the agents, so it never hides a
    failing streak."""
    real = [r for r in runs if r.get("status") == "completed" and r.get("display_title") != STATUS_RUN
            and r.get("conclusion") not in ("skipped", "cancelled", None)]
    streak = []
    for r in real:
        if r.get("conclusion") == "success":
            break
        streak.append(r)
    return streak


def evaluate(f: Facts, t: Thresholds = Thresholds()) -> list[Alert]:
    interval = t.interval_minutes * 60
    repeat = t.repeat_hours * 3600
    alerts: list[Alert] = []
    problems = 0                                  # conditions active now, sent or not

    # actions-failing: anchored on the run that made it a streak, so the first
    # alert comes in the first watchdog run after that run finished.
    real = [r for r in f.runs if r.get("status") == "completed"
            and r.get("conclusion") not in ("skipped", "cancelled", None)]
    streak = _streak(f.runs)
    ok = [r for r in real if r.get("conclusion") == "success"]
    last_ok = ts(ok[0].get("updated_at")) if ok else None
    if len(streak) >= t.failure_streak:
        problems += 1
        crossing = streak[-t.failure_streak]      # newest-first: the run that hit the threshold
        since = ts(crossing.get("updated_at")) or ts(crossing.get("created_at"))
        if since is not None and due(f.now - since, 0, interval, repeat):
            last = f"{_hours(f.now - last_ok)} ago" if last_ok is not None else "unknown"
            more = "+" if len(streak) == len(real) else ""
            found = diagnose(f.failure_notes)
            why = (f" Why: {found[0]} What to do: {found[1]}" if found
                   else " Why: unknown (the failed jobs left no message). Open the run.")
            alerts.append(Alert("actions-failing", "critical",
                                f"{len(streak)}{more} `ledgerslab` runs in a row have failed "
                                f"(newest: {streak[0].get('conclusion')}; last success {last}).{why}",
                                streak[0].get("html_url")))

    # run-stuck: queued or in progress far longer than any job may run.
    for run in f.active_runs:
        started = ts(run.get("run_started_at")) or ts(run.get("created_at"))
        if started is None or f.now - started < t.stuck_minutes * 60:
            continue
        problems += 1
        if due(f.now - started, t.stuck_minutes * 60, interval, repeat):
            alerts.append(Alert(f"run-stuck:{run.get('id')}", "critical",
                                f"`{run.get('name')}` run has been {run.get('status')} for "
                                f"{_hours(f.now - started)}.", run.get("html_url")))

    # Configuration: without trusted ids every task looks untrusted, so the
    # task rules would raise false "idle" alerts. Say so instead of guessing.
    if not f.trusted or not f.has_token:
        problems += 1
        missing = " and ".join(x for x, gone in (("trusted author ids", not f.trusted),
                                                 ("a GitHub token", not f.has_token)) if gone)
        if f.now % 86400 < interval:
            alerts.append(Alert("watchdog-config", "warning",
                                f"The watchdog has no {missing}, so it cannot tell whether tasks are "
                                "queued or picked up. Set LEDGERSLAB_WATCHDOG_TRUSTED_IDS and "
                                "LEDGERSLAB_WATCHDOG_TOKEN (see docs/watchdog.md)."))
    else:
        eligible = [i for i in f.open_issues
                    if why_ineligible(i, f.trusted) is None and not DEPENDENCY.search(i.get("body") or "")]
        if not eligible:
            since = f.last_task_closed_at
            if since is None:
                problems += 1
                if f.now % repeat < interval:
                    alerts.append(Alert("queue-empty", "warning",
                                        "No agent task is queued (`agent-task` + `ready`), and the "
                                        "last finished task is unknown. The agents are idle."))
            elif f.now - since >= t.empty_hours * 3600:
                problems += 1
                if due(f.now - since, t.empty_hours * 3600, interval, repeat):
                    alerts.append(Alert("queue-empty", "warning",
                                        f"No agent task has been queued for {_hours(f.now - since)}. "
                                        "The agents are idle: label issues `agent-task` and `ready`."))
        for issue in eligible:
            updated = ts(issue.get("updated_at"))
            if updated is None or f.now - updated < t.pickup_hours * 3600:
                continue
            problems += 1
            if due(f.now - updated, t.pickup_hours * 3600, interval, repeat):
                alerts.append(Alert(f"not-picked-up:{issue.get('number')}", "warning",
                                    f"Task #{issue.get('number')} is ready but untouched for "
                                    f"{_hours(f.now - updated)}: {issue.get('title')}",
                                    issue.get("html_url")))

    # needs-human: decisions waiting for a person.
    for issue in f.open_issues:
        names = {lab.get("name") for lab in issue.get("labels") or [] if isinstance(lab, dict)}
        if "needs-human" not in names or "pull_request" in issue:
            continue
        problems += 1
        updated = ts(issue.get("updated_at"))
        if updated is not None and due(f.now - updated, 0, interval, t.decision_repeat_hours * 3600):
            alerts.append(Alert(f"needs-human:{issue.get('number')}", "decision",
                                f"#{issue.get('number')} needs your decision: {issue.get('title')}",
                                issue.get("html_url")))

    # daily all-clear (dead-man's switch), only when nothing at all is wrong,
    # not merely when nothing is due in this window.
    day_s = f.now % 86400
    if not problems and 0 <= day_s - t.daily_hour_utc * 3600 < interval:
        last = _hours(f.now - last_ok) + " ago" if last_ok is not None else "unknown"
        alerts.append(Alert("daily", "ok",
                            f"Watchdog OK. Last successful sweep: {last}."))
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
        for status in ACTIVE:
            active += self.get(f"/actions/runs?status={status}&per_page=100").get("workflow_runs") or []
        issues: list[dict] = []
        for page in range(1, 4):                  # up to 300 open issues and pull requests
            batch = self.get(f"/issues?state=open&per_page=100&page={page}") or []
            issues += [i for i in batch if "pull_request" not in i]
            if len(batch) < 100:
                break
        closed = self.get("/issues?state=closed&labels=agent-task&sort=updated&direction=desc&per_page=30")
        closed_at = [ts(i.get("closed_at")) for i in closed if "pull_request" not in i]
        closed_at = [c for c in closed_at if c is not None]
        return Facts(now=now, runs=runs, active_runs=active, open_issues=issues,
                     last_task_closed_at=max(closed_at) if closed_at else None, trusted=trusted,
                     failure_notes=self.failure_notes(runs), has_token=bool(self.token))

    def failure_notes(self, runs: list[dict]) -> list[str] | None:
        """The messages the newest failed run *of the current streak* left on
        its failed jobs (read-only). None when they could not be read."""
        failed = next((r for r in _streak(runs) if r.get("conclusion") in FAILED), None)
        if not failed:
            return []
        notes: list[str] = []
        try:
            jobs = self.get(f"/actions/runs/{int(failed['id'])}/jobs?per_page=30").get("jobs") or []
            for job in [j for j in jobs if j.get("conclusion") in FAILED][:3]:
                for a in self.get(f"/check-runs/{int(job['id'])}/annotations") or []:
                    msg = str(a.get("message") or "").strip()
                    if msg and msg not in notes:
                        notes.append(msg[:300])
        except Exception:
            return notes or None
        return notes


# -- notifying -----------------------------------------------------------

def _esc(text: str) -> str:
    """Slack mrkdwn escaping: an issue title or job message can never ping a
    channel (<!channel>) or disguise a link (<url|text>)."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def message(repo: str, alerts: list[Alert]) -> str:
    lines = [f"*Ledger's Lab watchdog* ({_esc(repo)})"]
    for a in alerts:
        url = a.url if isinstance(a.url, str) and re.fullmatch(r"https://[^\s<>|]+", a.url) else None
        link = f" <{url}|open>" if url else ""
        lines.append(f"{ICON[a.severity]} {_esc(a.text)}{link}")
    return "\n".join(lines)


def send(webhook: str, text: str, transport=urllib_transport) -> None:
    webhook = (webhook or "").strip()
    if not re.fullmatch(r"https://\S+", webhook):
        raise ValueError("the alert webhook must be an https:// URL")
    try:
        status, _ = transport("POST", webhook, {"Content-Type": "application/json"},
                              json.dumps({"text": text}).encode(), 30)
    except Exception as exc:
        # Never echo the webhook URL or anything quoting it: it is a credential.
        raise RuntimeError(f"alert webhook could not be reached ({type(exc).__name__})") from None
    if not 200 <= status < 300:
        raise RuntimeError(f"alert webhook returned {status}")


# -- email ---------------------------------------------------------------

_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
EMAIL = re.compile(r"[A-Za-z0-9._%+'-]{1,64}@(?:" + _LABEL + r"\.){1,10}[A-Za-z]{2,63}")


def _one_line(text: str) -> str:
    """Untrusted text made safe for one line of an email: every control or
    format character and every line or paragraph separator becomes a space,
    so a crafted issue title can neither add a header nor make the message
    impossible to build (which would silence the alert)."""
    out = "".join(" " if unicodedata.category(c)[0] == "C" or unicodedata.category(c) in ("Zl", "Zp")
                  else c for c in str(text))
    return re.sub(r" {2,}", " ", out).strip()
SEVERITY_WORD = {"critical": "Critical", "warning": "Warning", "decision": "Needs you", "ok": "All clear"}


@dataclass(frozen=True)
class EmailConfig:
    """Where and how to email alerts. Every field comes from the environment;
    the password is a credential and is never printed."""
    to: tuple[str, ...]
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    sender: str

    @classmethod
    def from_env(cls, env) -> "EmailConfig | None":
        """None when email is not configured at all; ValueError when it is
        configured but incomplete or unsafe, so a typo is reported, not ignored."""
        names = ("LEDGERSLAB_ALERT_EMAIL", "LEDGERSLAB_SMTP_HOST", "LEDGERSLAB_SMTP_USER",
                 "LEDGERSLAB_SMTP_PASSWORD")
        values = {n: (env.get(n) or "").strip() for n in names}
        # The password keeps inner and outer spaces (only a pasted line break is dropped).
        values["LEDGERSLAB_SMTP_PASSWORD"] = (env.get("LEDGERSLAB_SMTP_PASSWORD") or "").strip("\r\n")
        if not any(values.values()):
            return None
        missing = [n for n, v in values.items() if not v]
        if missing:
            raise ValueError("email alerts are half set up; missing " + ", ".join(missing))
        to = tuple(a.strip() for a in values["LEDGERSLAB_ALERT_EMAIL"].split(",") if a.strip())
        sender = (env.get("LEDGERSLAB_ALERT_FROM") or values["LEDGERSLAB_SMTP_USER"]).strip()
        if not to or len(to) > 10 or not all(EMAIL.fullmatch(a) for a in (*to, sender)):
            raise ValueError("LEDGERSLAB_ALERT_EMAIL and the sender must be plain email addresses")
        host = values["LEDGERSLAB_SMTP_HOST"]
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
            raise ValueError("LEDGERSLAB_SMTP_HOST must be a host name")
        try:
            port = int(env.get("LEDGERSLAB_SMTP_PORT") or 587)
        except ValueError:
            raise ValueError("LEDGERSLAB_SMTP_PORT must be a number") from None
        if port not in (465, 587):
            raise ValueError("LEDGERSLAB_SMTP_PORT must be 465 (TLS) or 587 (STARTTLS)")
        return cls(to, host, port, values["LEDGERSLAB_SMTP_USER"],
                   values["LEDGERSLAB_SMTP_PASSWORD"], sender)


def email_message(repo: str, alerts: list[Alert], cfg: EmailConfig) -> EmailMessage:
    """Plain text: no markup to escape, and header values cannot carry a
    line break, so an issue title cannot add a header or a recipient."""
    worst = alerts[0].severity if alerts else "ok"
    first = _one_line(alerts[0].text if alerts else "nothing to report")
    msg = EmailMessage()
    msg["Subject"] = f"Ledger's Lab watchdog: {SEVERITY_WORD.get(worst, worst)}: {first[:90]}"
    msg["From"] = cfg.sender
    msg["To"] = ", ".join(cfg.to)
    lines = [f"Ledger's Lab watchdog ({_one_line(repo)})", ""]
    for a in alerts:
        url = a.url if isinstance(a.url, str) and re.fullmatch(r"https://[^\s<>|]+", a.url) else None
        lines.append(f"- {SEVERITY_WORD.get(a.severity, a.severity)}: {_one_line(a.text)}")
        if url:
            lines.append(f"  {url}")
    lines += ["", "This message comes from the watchdog cron job on Render. It reads GitHub only."]
    msg.set_content("\n".join(lines))
    return msg


def send_email(cfg: EmailConfig, msg: EmailMessage, smtp=None, timeout: float = 30) -> None:
    """Send over TLS only: implicit TLS on 465, STARTTLS on 587 (refused if the
    server will not upgrade). Errors name the failure, never the password."""
    context = ssl.create_default_context()
    try:
        if cfg.port == 465:
            server = (smtp or smtplib.SMTP_SSL)(cfg.host, cfg.port, timeout=timeout, context=context)
        else:
            server = (smtp or smtplib.SMTP)(cfg.host, cfg.port, timeout=timeout)
        with server:
            if cfg.port == 587:
                server.ehlo()
                if not server.has_extn("starttls"):
                    raise RuntimeError("the mail server does not offer STARTTLS")
                server.starttls(context=context)
                server.ehlo()
            server.login(cfg.user, cfg.password)
            refused = server.send_message(msg, from_addr=cfg.sender, to_addrs=list(cfg.to))
        if refused:
            raise RuntimeError(f"the mail server refused {len(refused)} of {len(cfg.to)} recipient(s)")
    except RuntimeError:
        raise
    except smtplib.SMTPAuthenticationError:
        raise RuntimeError("the mail server refused the sign-in (check the app password)") from None
    except Exception as exc:
        raise RuntimeError(f"email could not be sent ({type(exc).__name__})") from None


def _ids(raw: str) -> set[int]:
    return {int(x) for x in re.findall(r"\d+", raw or "")}


def _interval(raw) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 15.0
    return value if 1 <= value <= 24 * 60 else 15.0


def run(repo: str, env=os.environ, transport=urllib_transport, now: float | None = None,
        dry_run: bool = False, out=sys.stdout, smtp=None) -> int:
    """One watchdog pass. Exit 0 when all is well or alerts were delivered to
    every configured channel; 1 when no channel is set, a channel is set up
    wrongly, or any delivery failed."""
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    t = Thresholds(interval_minutes=_interval(env.get("LEDGERSLAB_WATCHDOG_INTERVAL_MIN") or 15))
    trusted = _ids(env.get("LEDGERSLAB_WATCHDOG_TRUSTED_IDS")
                   or env.get("LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS") or "")
    token = env.get("LEDGERSLAB_WATCHDOG_TOKEN") or env.get("LEDGERSLAB_TOWER_TOKEN")
    webhook = (env.get("LEDGERSLAB_ALERT_WEBHOOK") or "").strip()
    try:
        email = EmailConfig.from_env(env)
        email_error = None
    except ValueError as exc:
        email, email_error = None, str(exc)
    try:
        facts = GitHubReader(repo, token, transport).facts(now, trusted)
        alerts = evaluate(facts, t)
    except Exception as exc:  # GitHub unreachable is itself worth an alert (hourly, not every run)
        alerts = []
        if now % 3600 < t.interval_minutes * 60:
            alerts = [Alert("watchdog-error", "critical",
                            f"The watchdog could not read GitHub: {type(exc).__name__}: {exc}")]
        print(f"watchdog: could not read GitHub: {type(exc).__name__}", file=out)
    if email_error:
        print(f"watchdog: {email_error}", file=out)
    if not webhook and not email and not dry_run:
        print("watchdog: no alert channel is set (LEDGERSLAB_ALERT_EMAIL with SMTP settings, or "
              "LEDGERSLAB_ALERT_WEBHOOK); no alert can reach a person", file=out)
        if alerts:
            print(message(repo, alerts), file=out)
        return 1
    if not alerts:
        print("watchdog: nothing to report", file=out)
        return 1 if email_error else 0
    text = message(repo, alerts)
    print(text, file=out)
    if dry_run:
        return 1 if email_error else 0
    failed = bool(email_error)
    if webhook:
        try:
            send(webhook, text, transport)
        except Exception as exc:
            print(f"watchdog: delivery failed: {exc}", file=out)
            failed = True
    if email:
        try:
            send_email(email, email_message(repo, alerts, email), smtp)
            print(f"watchdog: emailed {len(email.to)} recipient(s)", file=out)
        except Exception as exc:
            print(f"watchdog: email delivery failed: {exc}", file=out)
            failed = True
    return 1 if failed else 0
