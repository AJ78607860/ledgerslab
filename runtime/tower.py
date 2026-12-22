"""Read-only Control Tower over GitHub and a locally mounted runtime ledger."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import parse_qs, quote, urlsplit

from .control import ControlError
from .hosting import MAX_INGEST_BYTES, SESSION_COOKIE, verify_body
from .store import AWAITING_CI, DONE, MERGE_READY, READY
from .telemetry import numeric_usage

ASSETS = Path(__file__).parent / "tower_assets"
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
KEY = re.compile(r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)")
SHA = re.compile(r"[0-9a-f]{40,64}")
CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#([1-9][0-9]*)\b", re.I)
DEPENDS = re.compile(r"(?im)^\s*(?:[-*]\s+)?depends on:?\s+#([1-9][0-9]*)\b")
HOLD = {"hold", "needs-aj", "needs-human", "design:needed"}
TASK_LABELS = {"agent-task", "ready", "building", "hold", "design:needed"}
GOOD_CHECKS = {"success", "neutral", "skipped"}
HEARTBEAT_TTL = 90
STREAMS = threading.BoundedSemaphore(8)  # concurrent Quadrahelm event streams
REPLAY_WINDOW = 2000  # the most recorded events one Time Machine window returns (jarvis.js knows this number)
TOKEN = re.compile(
    r"(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{20,})"
)


def _safe(value, limit=250):
    return TOKEN.sub("[redacted]", str(value or ""))[:limit]


def _labels(item):
    return {_safe(label.get("name"), 100).lower() for label in item.get("labels", [])}


def _nullable_sum(rows, field):
    known = [r[field] for r in rows if r[field] is not None]
    return {"value": round(sum(known), 8) if known else None, "reported": len(known),
            "total": len(rows)}


def _usage(rows):
    return {name: _nullable_sum(rows, column) for name, column in (
        ("input", "input_tokens"), ("output", "output_tokens"),
        ("cached", "cached_input_tokens"), ("reasoning", "reasoning_output_tokens"),
        ("cost", "cost_usd"))}


def _number(value):
    return value if isinstance(value, (float, int)) and math.isfinite(value) and value >= 0 else None


def _json_value(raw, expected):
    try:
        value = json.loads(raw or "")
    except (TypeError, ValueError):
        return expected()
    return value if isinstance(value, expected) else expected()


def _pr_view(repo, pr):
    return {
        "number": pr["number"], "title": _safe(pr.get("title")),
        "url": f"https://github.com/{repo}/pull/{pr['number']}",
        "state": "merged" if pr.get("merged_at") else pr.get("state"),
        "draft": bool(pr.get("draft")), "branch": _safe(pr["head"].get("ref")),
        "head": pr["head"].get("sha"), "opened": pr.get("created_at"),
        "merged": pr.get("merged_at"), "author": _safe((pr.get("user") or {}).get("login")),
        "labels": sorted(_labels(pr)),
    }


def _task_status(issue, prs, local, now):
    if any(pr["state"] == "merged" for pr in prs):
        return "merged"
    if issue.get("state") == "closed":
        return "closed"
    if set(issue["labels"]) & HOLD or local.get("held"):
        return "blocked"
    if local.get("needs_human"):
        return "failed"
    if local.get("lease_owner") and local.get("lease_expires", 0) > now:
        return "running"
    pr = next((p for p in prs if p["state"] == "open"), None)
    if local.get("stage") == MERGE_READY:
        return "awaiting approval"
    if pr:
        if pr["draft"]:
            return "in progress"
        if set(pr["labels"]) & HOLD:
            return "blocked"
        if local.get("stage") == AWAITING_CI:
            return "awaiting CI"
        return "in review"
    if "building" in issue["labels"]:
        return "in progress"
    if local.get("stage") == READY or "ready" in issue["labels"]:
        return "queued"
    return "open"


class Tower:
    """A bounded snapshot of authorised repositories and independent ledger telemetry.

    The supplied reader implements GET only. Never passes caller-supplied paths
    to that reader. Missing sources are kept visible and labelled as such.
    """

    def __init__(self, state_path, projects, reader, *, clock=time.time, refresh_seconds=45,
                 required_checks=None, focus_issues=None, budget_policy=None, historical_usage=None):
        for repository in projects.values():
            if repository is not None and not REPO.fullmatch(repository):
                raise ValueError("invalid project repository")
        self.path = Path(state_path).resolve()
        self.projects = dict(projects)
        self.reader = reader
        self.clock = clock
        self.refresh_seconds = refresh_seconds
        self.required_checks = required_checks or {}
        self.focus_issues = focus_issues or {}
        self.budget_policy = budget_policy
        self.historical_usage = historical_usage or {}
        self._cached = {}
        self._lock = threading.Lock()

    def _get(self, project, suffix):
        # A mapping may hold separate, downscoped installation clients.
        reader = self.reader.get(project) if isinstance(self.reader, dict) else self.reader
        if reader is None:
            raise LookupError("no GitHub reader configured")
        return reader.get("/repos/" + self.projects[project] + suffix)

    def _read_ledger(self):
        empty = {"status": "unavailable", "tasks": {}, "runs": [], "invocations": [],
                 "events": [], "unscoped_calls": None, "stops": []}
        if not self.path.is_file():
            return empty
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                return self._query_ledger(db, empty)
        except sqlite3.Error:
            return empty

    def _query_ledger(self, db, result):
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"tasks", "spend", "audit"} <= tables:
            return result
        result = dict(result, status="connected")
        repos = {repo.lower() for repo in self.projects.values() if repo}
        def scope(key):
            match = KEY.fullmatch(key or "")
            return bool(match and match[1].lower() in repos)
        def select(query):
            return (dict(row) for row in db.execute(query))
        result["tasks"] = {r["key"]: r for r in select(
            "SELECT key,stage,held,needs_human,depends_on,head_sha,attempts,lease_owner,"
            "lease_expires,created_at,updated_at FROM tasks") if scope(r["key"])}
        result["events"] = [
            r for r in select("SELECT seq,ts,key,actor,action FROM audit ORDER BY seq DESC LIMIT 1000")
            if scope(r["key"])
        ][:200]
        if "stops" in tables:
            result["stops"] = [r["scope"] for r in select("SELECT scope FROM stops")
                               if r["scope"] in ("global", "*") or
                               any(r["scope"] == "project:" + repo for repo in repos)]
        if "worker_runs" in tables:
            result["runs"] = [r for r in select(
                "SELECT id,task,agent_id,function,provider,vendor,model,runner,started_at,finished_at,"
                "heartbeat_at,outcome,steps,tests_passed,tool_calls,prompt_version FROM worker_runs "
                "ORDER BY started_at DESC LIMIT 1000") if scope(r["task"])]
        extra = (
            "i.worker_run_id,i.response_model,i.duration_seconds,i.status AS outcome,"
            "i.cached_input_tokens,i.reasoning_output_tokens,i.provider_usage,i.pricing_version"
            if "invocations" in tables else
            "NULL AS worker_run_id,NULL AS response_model,NULL AS duration_seconds,NULL AS outcome,"
            "NULL AS cached_input_tokens,NULL AS reasoning_output_tokens,NULL AS provider_usage,"
            "NULL AS pricing_version"
        )
        join = "LEFT JOIN invocations i ON i.spend_id=s.id" if "invocations" in tables else ""
        results = list(select(
            "SELECT s.id,s.ts,s.task,s.provider,s.model,s.input_tokens,s.output_tokens,"
            "CASE WHEN s.input_tokens IS NOT NULL AND s.output_tokens IS NOT NULL THEN s.actual_usd"
            " END AS cost_usd," + extra + " FROM spend s " + join +
            " WHERE s.status='settled' ORDER BY s.ts DESC LIMIT 5000"))
        result["unscoped_calls"] = sum(1 for row in results if not KEY.fullmatch(row["task"] or ""))
        public_fields = (
            "provider", "model", "response_model", "outcome", "pricing_version",
        )
        for row in results:
            if not scope(row["task"]):
                continue
            for key in public_fields:
                if row[key] is not None:
                    row[key] = _safe(row[key])
            row["provider_usage"] = numeric_usage(_json_value(row["provider_usage"], dict))
            result["invocations"].append(row)
        return result

    def _github(self, project, now):
        repository = self.projects[project]
        with self._lock:
            cached = self._cached.get(project)
            if cached and now - cached["attempted_at"] < self.refresh_seconds:
                return cached
            try:
                issues = self._get(project, "/issues?state=all&sort=updated&direction=desc&per_page=100")
                prs = self._get(project, "/pulls?state=all&sort=updated&direction=desc&per_page=100")
                known = {i["number"] for i in issues}
                for number in self.focus_issues.get(project, ()):
                    if number not in known:
                        issues.append(self._get(project, f"/issues/{int(number)}"))
                fresh = {"issues": issues, "prs": prs, "fetched_at": self.clock(),
                         "attempted_at": now, "status": "connected"}
            except Exception as exc:
                # Reader may use its own transport/permission exception type.
                fresh = self._unavailable(cached, now, exc)
            self._cached[project] = fresh
            return fresh

    @staticmethod
    def _unavailable(cached, now, exc):
        return {**(cached or {"issues": [], "prs": [], "fetched_at": None}),
                "attempted_at": now, "status": "stale" if cached and cached["fetched_at"] is not None
                else "unavailable", "error": type(exc).__name__}

    def _project_view(self, project, ledger, now):
        repository = self.projects[project]
        if repository is None:
            return {"name": project, "status": "not authorised", "tasks": [],
                    "fetched_at": None, "invocations": [], "workers": [],
                    # Unknown is not zero: nothing about this project's workers was observed.
                    "workers_observed": False}
        source = self._github(project, now)
        ref = repository.lower()
        scoped = lambda row: row["task"].startswith(ref + "#")
        invocations = [r for r in ledger["invocations"] if scoped(r)]
        runs = [r for r in ledger["runs"] if scoped(r)]
        issues = {i["number"]: i for i in source["issues"] if "pull_request" not in i}
        prs_by_issue = defaultdict(list)
        for pr in source["prs"]:
            numbers = {int(number) for number in CLOSES.findall(pr.get("body") or "")}
            if not numbers:
                branch_match = re.fullmatch(r"agent/issue-([1-9][0-9]*)", pr["head"].get("ref") or "")
                source_repo = (pr["head"].get("repo") or {}).get("full_name", "").lower()
                if branch_match and source_repo == ref:
                    numbers.add(int(branch_match[1]))
            for number in numbers:
                prs_by_issue[number].append(_pr_view(repository, pr))

        numbers = {
            number for number, issue in issues.items()
            if issue.get("state") == "open" or _labels(issue) & TASK_LABELS
        }
        numbers.update(number for number in prs_by_issue if number in issues)
        numbers.update(int(m[2]) for key in ledger["tasks"] if (m := KEY.fullmatch(key))
                       and m[1] == ref)
        numbers.update(self.focus_issues.get(project, ()))
        tasks = []
        for number in sorted(numbers, reverse=True):
            key = f"{ref}#{number}"
            local = ledger["tasks"].get(key, {})
            raw = issues.get(number, {})
            if not local and not raw:
                continue
            deps = {int(d) for d in DEPENDS.findall(raw.get("body") or "")}
            deps.update(int(m[2]) for d in _json_value(local.get("depends_on"), list)
                        if isinstance(d, str) and (m := KEY.fullmatch(d)) and m[1] == ref)
            task = {
                "number": number, "key": key, "focus": number in self.focus_issues.get(project, ()),
                "title": _safe(raw.get("title")) or f"Issue #{number}",
                "url": f"https://github.com/{repository}/issues/{number}",
                "state": raw.get("state"), "labels": sorted(_labels(raw)), "dependencies": sorted(deps),
                "assignees": [_safe(user.get("login")) for user in raw.get("assignees", [])],
                "created_at": raw.get("created_at"), "updated_at": raw.get("updated_at"),
                "stage": local.get("stage"), "attempts": local.get("attempts"),
                "prs": sorted(prs_by_issue[number], key=lambda p: p["state"] != "open"),
                "worker": _safe(local.get("lease_owner")) if local.get("lease_expires", 0) > now else None,
            }
            task["status"] = _task_status(task, task["prs"], local, now)
            blockers = [f"Label: {label}" for label in sorted(set(task["labels"]) & HOLD)]
            for dep in task["dependencies"]:
                # Runtime gates on completed dependencies. An unobserved node
                # is neither falsely shown as complete nor dropped.
                dep_local = ledger["tasks"].get(f"{ref}#{dep}", {})
                if dep_local and dep_local.get("stage") == DONE:
                    continue
                if not dep_local and issues.get(dep, {}).get("state") == "closed":
                    continue
                blockers.append(f"Dependency #{dep} incomplete or unknown")
            if blockers and task["status"] in ("queued", "open"):
                task["status"] = "blocked"
            if task["status"] == "failed":
                blockers.append("Retry limit reached; human intervention required")
            if task["state"] == "open" and "agent-task" in task["labels"] and "ready" not in task["labels"]:
                blockers.append("Ready label missing")
            if local.get("held"):
                blockers.append("Runtime hold")
            if {"global", "*", "project:" + ref} & set(ledger["stops"]):
                blockers.append("Runtime stop switch active")
            task["blockers"] = blockers
            tasks.append(task)
        tasks.sort(key=lambda t: (
            t["number"] not in self.focus_issues.get(project, ()), t["status"] in ("closed", "merged"),
            t["status"] == "open", -t["number"]))
        calls_by_run = defaultdict(list)
        for invocation in invocations:
            calls_by_run[invocation["worker_run_id"]].append(invocation)
        workers = [self._worker_view(r, calls_by_run[r["id"]], now) for r in runs]
        return {
            "name": project, "repository": repository, "status": source["status"],
            "fetched_at": source["fetched_at"], "tasks": tasks, "workers": workers,
            # With no ledger, an empty list means "not observed", not "no workers".
            "workers_observed": ledger["status"] != "unavailable",
            "metrics": self._metrics(tasks, invocations),
            "historical_usage": self.historical_usage.get(project), "required_checks": list(sorted(
                self.required_checks.get(project, ()))),
        }

    @staticmethod
    def _worker_view(run, calls, now):
        row = {k: _safe(v) if isinstance(v, str) else v for k, v in run.items()}
        finished = row["finished_at"]
        heartbeat = row["heartbeat_at"]
        row["availability"] = ("busy" if finished is None and heartbeat and now - heartbeat <= HEARTBEAT_TTL
                               else "stale" if finished is None else "unknown")
        end = finished if finished is not None else min(now, heartbeat or row["started_at"])
        row["active_seconds"] = max(0, end - row["started_at"])
        row["response_models"] = sorted({c["response_model"] for c in calls if c["response_model"]})
        row["usage"] = _usage(calls)
        return row

    @staticmethod
    def _metrics(tasks, calls):
        durations = sorted(c["duration_seconds"] for c in calls if _number(c["duration_seconds"]) is not None)
        latency = {str(p): durations[max(0, math.ceil(len(durations) * p / 100) - 1)]
                   if durations else None for p in (50, 95, 99)}
        days = defaultdict(list)
        for call in calls:
            days[datetime.fromtimestamp(call["ts"], timezone.utc).strftime("%Y-%m-%d")].append(call)
        unique_prs = {pr["number"]: pr for t in tasks for pr in t["prs"]}
        merged = [pr for pr in unique_prs.values() if pr["state"] == "merged"]
        def lead_time(pr):
            try:
                start, end = (datetime.fromisoformat(pr[field].replace("Z", "+00:00"))
                              for field in ("opened", "merged"))
                return (end - start).total_seconds()
            except (TypeError, AttributeError, ValueError):
                return None
        lead_times = [seconds for pr in merged if (seconds := lead_time(pr)) is not None]
        return {
            "usage": _usage(calls), "invocations": len(calls), "error_calls": sum(
                call["outcome"] == "error" for call in calls),
            "outcome_samples": sum(call["outcome"] is not None for call in calls),
            "latency": latency, "latency_samples": len(durations),
            "days": [{"date": day, "invocations": len(rows), "usage": _usage(rows)}
                     for day, rows in sorted(days.items())][-30:],
            "prs_opened": len(unique_prs), "prs_merged": len(merged),
            "time_to_merge_seconds": round(sum(lead_times) / len(lead_times), 2) if lead_times else None,
            "time_to_merge_samples": len(lead_times),
        }

    def snapshot(self):
        now = self.clock()
        ledger = self._read_ledger()
        views = [self._project_view(project, ledger, now) for project in self.projects]
        visible = {task["key"] for project in views for task in project["tasks"]}
        events = [{**r, "actor": _safe(r["actor"]), "action": _safe(r["action"])}
                  for r in ledger["events"] if r["key"] in visible]
        cap = self.budget_policy.total_usd if self.budget_policy else None
        return {
            "observed_at": now, "projects": views, "events": events,
            "ledger": {"status": ledger["status"], "unscoped_calls": ledger["unscoped_calls"],
                       "stops": ledger["stops"], "total_budget_usd": cap, "sample_limit": 5000},
            "refresh_seconds": self.refresh_seconds,
        }

    def task(self, project, number):
        if project not in self.projects or not self.projects[project]:
            return None
        ledger = self._read_ledger()
        view = self._project_view(project, ledger, self.clock())
        task = next((t for t in view["tasks"] if t["number"] == number), None)
        if task is None:
            return None
        calls = [r for r in ledger["invocations"] if r["task"] == task["key"]]
        task["usage"] = _usage(calls)
        task["invocations"] = calls[:100]
        task["runs"] = [r for r in view["workers"] if r["task"] == task["key"]]
        created = ledger["tasks"].get(task["key"], {}).get("created_at")
        first_run = min((r["started_at"] for r in task["runs"]), default=None)
        task["before_first_run_seconds"] = (max(0, first_run - created)
                                             if first_run is not None and created is not None else None)
        task["events"] = [
            {**r, "actor": _safe(r["actor"]), "action": _safe(r["action"])}
            for r in ledger["events"] if r["key"] == task["key"]
        ]
        pull = next(iter(task["prs"]), None)
        task["evidence"] = self._evidence(project, pull) if pull else None
        if task["evidence"]:
            task["blockers"] += task["evidence"]["blockers"]
        return task

    def _evidence(self, project, pull):
        blockers = []
        evidence = {"pull": pull, "checks": None, "reviews": None, "blockers": blockers,
                    "mergeability": None, "head_consistent": None, "review_status": "unknown"}
        number = pull["number"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            detail_future = pool.submit(self._get, project, f"/pulls/{number}")
            reviews_future = pool.submit(self._get, project, f"/pulls/{number}/reviews?per_page=100")
            try:
                pr = detail_future.result()
            except Exception:
                blockers.append("Current PR head and merge eligibility unknown")
                return evidence
            head = pr["head"].get("sha") or ""
            evidence["pull"] = _pr_view(self.projects[project], pr)
            evidence["head_consistent"] = head == pull["head"]
            evidence["mergeability"] = _safe(pr.get("mergeable_state")) or None
            if SHA.fullmatch(head):
                checks_future = pool.submit(self._get, project,
                                            f"/commits/{head}/check-runs?filter=latest&per_page=100")
                try:
                    runs = checks_future.result()["check_runs"]
                    evidence["checks"] = [{
                        "name": _safe(run.get("name")), "status": _safe(run.get("status")),
                        "conclusion": _safe(run.get("conclusion")) or None,
                        "app": _safe((run.get("app") or {}).get("slug")),
                    } for run in runs]
                except Exception:
                    pass  # null is unknown
            try:
                reviews = reviews_future.result()
                evidence["reviews"] = [{
                    "reviewer": _safe((r.get("user") or {}).get("login")), "state": _safe(r.get("state")),
                    "at": r.get("submitted_at"), "current_head": r.get("commit_id") == head,
                } for r in reviews]
            except Exception:
                pass
        if not evidence["head_consistent"]:
            blockers.append("PR head moved since the project snapshot")
        self._gates(project, pr, evidence)
        return evidence

    def _gates(self, project, pr, evidence):
        if pr["state"] != "open":
            return
        blockers, checks, reviews = (evidence[key] for key in ("blockers", "checks", "reviews"))
        if pr.get("draft"):
            blockers.append("PR is a draft")
        if pr.get("mergeable") is False:
            blockers.append("GitHub reports merge conflicts")
        if evidence["mergeability"] in {"blocked", "behind", "dirty", "unstable", "unknown"}:
            blockers.append(f"GitHub merge state: {evidence['mergeability']}")
        if checks is None:
            blockers.append("Checks on current head unavailable")
        else:
            expected = set(self.required_checks.get(project, ()))
            passing = {c["name"] for c in checks if c["app"] == "github-actions" and
                       c["conclusion"] == "success" and c["status"] == "completed"}
            for missing in sorted(expected - passing - {c["name"] for c in checks
                                                        if c["status"] != "completed" or
                                                        c["conclusion"] not in GOOD_CHECKS}):
                blockers.append(f"Required check not verified: {missing}")
            blockers.extend(
                f"Check {c['name']}: {c['conclusion'] or c['status']}"
                for c in checks if c["status"] != "completed" or c["conclusion"] not in GOOD_CHECKS
            )
        if reviews is None:
            blockers.append("Current-head review evidence unavailable")
            return
        author = (pr.get("user") or {}).get("login")
        decisions = {r["reviewer"]: r for r in sorted(reviews, key=lambda r: r["at"] or "")
                     if r["reviewer"] != author and r["state"] in {"APPROVED", "CHANGES_REQUESTED"}}
        pending = pr.get("requested_reviewers", []) + pr.get("requested_teams", [])
        if any(r["state"] == "CHANGES_REQUESTED" for r in decisions.values()):
            evidence["review_status"] = "changes requested"
            blockers.append("GitHub review requests changes")
        elif any(r["state"] == "APPROVED" and r["current_head"] for r in decisions.values()):
            evidence["review_status"] = "approval recorded"
        elif pending:
            evidence["review_status"] = "review requested"
            blockers.append("Requested review pending")
        else:
            evidence["review_status"] = "no current-head approval observed"
            blockers.append("No independent current-head GitHub approval observed")


def _cookie_value(header, name):
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


def make_handler(tower, allowed_hosts, centre=None, hosting=None, jarvis=None, voice=None):
    """``hosting`` (hosted mode): {"session": SessionAuth, "auth": AdminAuth,
    "importer": LedgerImporter | None, "ingest_secret": bytes, "secure": bool,
    "team": team_from_env(...) | None}.
    Every page then requires a signed-in administrator. With team sign-in on
    (#166), invited people may also sign in with GitHub: an invited
    administrator counts as one, and a member reaches only ``MEMBER_PATHS``."""
    from .team import MEMBER_PATHS, STATE_COOKIE, TEAM_COOKIE, TeamError
    team = (hosting or {}).get("team")
    public = {"/login", "/login.js", "/login-intro.js", "/login-sound.js", "/login.css", "/admin.css", "/theme.js", "/jarvis-mark.svg", "/healthz",
              "/auth/github/status"}
    assets = {
        "/login": ("text/html; charset=utf-8", "login.html"),
        "/login.js": ("text/javascript; charset=utf-8", "login.js"),
        "/login-intro.js": ("text/javascript; charset=utf-8", "login-intro.js"),
        "/login-sound.js": ("text/javascript; charset=utf-8", "login-sound.js"),
        "/login.css": ("text/css; charset=utf-8", "login.css"),
        "/": ("text/html; charset=utf-8", "jarvis.html" if jarvis is not None else "index.html"),
        "/tower": ("text/html; charset=utf-8", "index.html"),
        "/jarvis.css": ("text/css; charset=utf-8", "jarvis.css"),
        "/jarvis.js": ("text/javascript; charset=utf-8", "jarvis.js"),
        "/jarvis-map.js": ("text/javascript; charset=utf-8", "jarvis-map.js"),
        "/jarvis-mark.svg": ("image/svg+xml", "jarvis-mark.svg"),
        "/github-mark.svg": ("image/svg+xml", "github-mark.svg"),
        "/tower.css": ("text/css; charset=utf-8", "tower.css"),
        "/tower.js": ("text/javascript; charset=utf-8", "tower.js"),
        "/admin": ("text/html; charset=utf-8", "admin.html"),
        "/admin.css": ("text/css; charset=utf-8", "admin.css"),
        "/admin.js": ("text/javascript; charset=utf-8", "admin.js"),
        "/theme.js": ("text/javascript; charset=utf-8", "theme.js"),
        "/team.js": ("text/javascript; charset=utf-8", "team.js"),
    }
    # The approved typefaces, served from here (SIL Open Font Licence; licences in fonts/).
    for _font in sorted((ASSETS / "fonts").glob("*.woff2")):
        assets["/fonts/" + _font.name] = ("font/woff2", "fonts/" + _font.name)
        public.add("/fonts/" + _font.name)
    # Provider marks (supplied by AJ; trademarks of their owners, see logos/README.md).
    for _logo in sorted((ASSETS / "logos").glob("*.svg")):
        assets["/logos/" + _logo.name] = ("image/svg+xml", "logos/" + _logo.name)
        public.add("/logos/" + _logo.name)

    class Handler(BaseHTTPRequestHandler):
        server_version = "ControlTower"

        def log_message(self, fmt, *args):
            return

        def _reply(self, status, content_type, body):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'self'; style-src 'self'; "
                             "connect-src 'self'; img-src 'self'; font-src 'self'; media-src 'self' blob:; base-uri 'none'; "
                             "form-action 'none'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, value):
            self._reply(status, "application/json; charset=utf-8",
                        json.dumps(value, ensure_ascii=False).encode())

        def _trusted(self):
            host = self.headers.get("Host", "").partition(":")[0].lower()
            return host in allowed_hosts and self.headers.get("Sec-Fetch-Site") not in (
                "cross-site", "same-site")

        def _person(self):
            """The person signed in with GitHub (team sign-in), with their
            current role, or None. The invite is checked on every request, so
            removing it ends the session at once."""
            if team is None:
                return None
            who = team["sessions"].read(self.headers.get("Cookie"))
            if not who or not isinstance(who.get("id"), int):
                return None
            role = team["invites"].role_of(who["id"])
            return {**who, "role": role} if role else None

        def _signed_in(self):
            """An administrator: the administrator password session, or an
            invited administrator signed in with GitHub."""
            if hosting is None:
                return False
            if hosting["session"].valid(self.headers.get("Cookie")):
                return True
            person = self._person()
            return bool(person) and person["role"] == "admin"

        def _member(self):
            """A signed-in member who is not an administrator."""
            person = self._person()
            return person if person and person["role"] == "member" else None

        def _gate(self, path):
            """Hosted mode: everything but the login page needs a session.
            Members reach only MEMBER_PATHS (deny by default)."""
            if hosting is None or path in public or self._signed_in():
                return True
            if self._member():
                if path in MEMBER_PATHS:
                    return True
                if path.startswith("/api/"):
                    self._json(403, {"error": "administrators only"})
                else:
                    self._redirect("/")
                return False
            if path.startswith("/api/"):
                self._json(401, {"error": "sign in required"})
            else:
                self.send_response(303)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            return False

        def _redirect(self, location, cookies=()):
            self.send_response(303)
            self.send_header("Location", location)
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _flags(self, same_site="Strict", path="/"):
            return f"; HttpOnly; SameSite={same_site}; Path={path}" + (
                "; Secure" if hosting["secure"] else "")

        def _callback_uri(self):
            host = self.headers.get("Host", "").partition(":")[0].lower()
            scheme = "https" if hosting["secure"] else "http"
            port = self.headers.get("Host", "").partition(":")[2]
            return f"{scheme}://{host}{':' + port if port and not hosting['secure'] else ''}/auth/github/callback"

        def _hop(self, location, cookies=()):
            """A tiny same-origin page that moves on to ``location``: after
            GitHub's cross-site redirect, a SameSite=Strict session cookie is
            only sent on a navigation that starts on this site."""
            body = (f'<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url={location}">'
                    f'<title>Signing in</title><a href="{location}">Continue</a>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(body)

        def _github_signin(self, parsed):
            """/auth/github/status (is it on), /auth/github (start) and
            /auth/github/callback (finish)."""
            host = self.headers.get("Host", "").partition(":")[0].lower()
            if host not in allowed_hosts:
                return self._json(403, {"error": "untrusted request origin"})
            if parsed.path == "/auth/github/status":
                return self._json(200, {"on": team is not None})
            if team is None:
                return self._json(404, {"error": "team sign-in is off"})
            if parsed.path == "/auth/github":
                try:
                    url, binding = team["github"].start(self._callback_uri())
                except TeamError as exc:
                    return self._json(503, {"error": str(exc)})
                return self._redirect(url, [f"{STATE_COOKIE}={binding}; Max-Age=600"
                                            + self._flags("Lax", "/auth/github")])
            if parsed.path != "/auth/github/callback":
                return self._json(404, {"error": "not found"})
            try:
                query = parse_qs(parsed.query, max_num_fields=8)
            except ValueError:
                query = {}
            clear_state = f"{STATE_COOKIE}=; Max-Age=0" + self._flags("Lax", "/auth/github")
            try:
                user, token = team["github"].finish(
                    (query.get("code") or [""])[0], (query.get("state") or [""])[0],
                    _cookie_value(self.headers.get("Cookie"), STATE_COOKIE), self._callback_uri())
            except TeamError:
                return self._hop("/login?team=failed", [clear_state])
            if team["invites"].admit(user["id"], user["login"]) is None:
                return self._hop("/login?team=not-invited&as=" + quote(user["login"]), [clear_state])
            session = team["sessions"].issue(user["id"], user["login"], token)
            return self._hop("/", [clear_state, f"{TEAM_COOKIE}={session}; Max-Age=43200" + self._flags()])

        def _team_api(self, method, path):
            if team is None:
                return self._json(404, {"error": "team sign-in is off"})
            if path == "/api/team/me":
                if method != "GET":
                    return self._json(405, {"error": "read-only"})
                person = self._person()
                if person is None and self._signed_in():
                    return self._json(200, {"login": None, "role": "admin", "via": "password"})
                if person is None:
                    return self._json(401, {"error": "sign in required"})
                return self._json(200, {"login": person["login"], "role": person["role"], "via": "github"})
            if path != "/api/team/people" or not self._signed_in():
                return self._json(403, {"error": "administrators only"})
            if method == "GET":
                return self._json(200, {"people": team["invites"].people()})
            if not self._trusted() or self.headers.get("X-Requested-With") != "ledgerslab-admin":
                return self._json(403, {"error": "untrusted request origin"})
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._json(415, {"error": "JSON required"})
            try:
                body = json.loads(self._body(4096))
                if not isinstance(body, dict):
                    raise ValueError
                actor = (self._person() or {}).get("login") or "administrator"
                if body.get("action") == "invite":
                    result = team["invites"].invite(body.get("login"), str(body.get("role") or "member"), actor)
                elif body.get("action") == "remove":
                    result = {"removed": team["invites"].remove(body.get("login"), actor)}
                else:
                    raise TeamError("action must be invite or remove")
            except TeamError as exc:
                return self._json(400, {"error": str(exc)})
            except (ValueError, TypeError, RecursionError):
                return self._json(400, {"error": "malformed request"})
            return self._json(200, result)

        def _body(self, limit):
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= limit:
                raise ValueError("payload size")
            return self.rfile.read(length)

        def _admin(self):
            """Administrator check for every control-centre API call."""
            if centre is None:
                self._json(404, {"error": "control centre not configured"})
                return False
            if self._signed_in():
                return True
            verdict = centre.auth.check(self.headers.get("X-Admin-Token"))
            if verdict != "ok":
                status = {"unconfigured": 503, "locked": 429}.get(verdict, 401)
                self._json(status, {"error": {
                    "unconfigured": "administrator token not configured: controls disabled",
                    "locked": "too many failed attempts; try again later",
                }.get(verdict, "administrator authorisation required")})
                return False
            return True

        def do_GET(self):
            parsed = urlsplit(self.path)
            if hosting is not None and parsed.path.startswith("/auth/github"):
                # GitHub sends the person back cross-site: checked by host, a
                # one-time state bound to this browser, and PKCE instead.
                return self._github_signin(parsed)
            if not self._trusted():
                return self._json(403, {"error": "untrusted request origin"})
            if parsed.path == "/healthz":
                return self._json(200, {"ok": True})
            if not self._gate(parsed.path):
                return None
            if parsed.path == "/" and hosting is not None and self._member():
                return self._reply(200, "text/html; charset=utf-8", (ASSETS / "team.html").read_bytes())
            if parsed.path.startswith("/api/team/"):
                return self._team_api("GET", parsed.path)
            if parsed.path == "/api/control":
                if self._admin():
                    self._json(200, centre.view())
                return None
            if parsed.path in assets:
                kind, file = assets[parsed.path]
                return self._reply(200, kind, (ASSETS / file).read_bytes())
            if parsed.path.startswith("/api/jarvis/"):
                return self._jarvis_get(parsed)
            if parsed.path == "/api/overview":
                from .overview import build_overview
                snap = tower.snapshot()
                cap = getattr(getattr(tower, "budget_policy", None), "weekly_cap", None)
                return self._json(200, build_overview(snap, cap))
            if parsed.path == "/api/snapshot":
                return self._json(200, tower.snapshot())
            if parsed.path == "/api/task":
                try:
                    query = parse_qs(parsed.query, max_num_fields=4)
                    name, = query.get("project", ())
                    id_text, = query.get("number", ())
                    if not re.fullmatch(r"[1-9][0-9]{0,9}", id_text):
                        raise ValueError
                    number = int(id_text)
                except ValueError:
                    return self._json(400, {"error": "project and issue number required"})
                task = tower.task(name, number)
                if task is not None:
                    return self._json(200, task)
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            path = urlsplit(self.path).path
            if hosting is not None and path == "/api/ingest":
                return self._ingest()
            if hosting is not None and path in ("/login", "/logout"):
                return self._login(path)
            if hosting is not None and path.startswith("/api/team/"):
                return self._team_api("POST", path)
            if hosting is not None and not self._signed_in() and self._member():
                return self._json(403, {"error": "administrators only"})
            if path.startswith("/api/jarvis/"):
                return self._jarvis_post(path)
            if path != "/api/control/change" or centre is None:
                return self._json(405, {"error": "read-only service"})
            if not self._trusted() or self.headers.get("X-Requested-With") != "ledgerslab-admin":
                return self._json(403, {"error": "untrusted request origin"})
            if not self._admin():
                return None
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._json(415, {"error": "JSON required"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
                result = centre.change(body.get("change"), str(body.get("reason") or ""),
                                       body.get("expected_version"))
            except ControlError as exc:
                return self._json(409 if "version" in str(exc) else 400, {"error": str(exc)})
            except (ValueError, TypeError):
                return self._json(400, {"error": "malformed request"})
            return self._json(200, result)

        # -- Quadrahelm ---------------------------------------------------------
        def _operator(self):
            """Writes need the signed-in administrator (hosted) or the
            administrator token (local), exactly like the control centre."""
            if centre is None:
                return False
            if self._signed_in():
                return True
            token = self.headers.get("X-Admin-Token")
            # Only a presented token counts as an attempt, so polling cannot
            # lock the administrator out of the control centre.
            return bool(token) and centre.auth.check(token) == "ok"

        def _caller(self):
            """A stable, non-secret identity for this caller's session, so a
            confirmation can only be used by the session that asked for it."""
            import hashlib
            raw = self.headers.get("X-Admin-Token") or ""
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == SESSION_COOKIE:
                    raw = "s:" + value
            if not raw:
                person = self._person()
                if person and person.get("sid"):
                    # An administrator signed in with GitHub: bound to their own session.
                    raw = "t:" + str(person["sid"])
            return hashlib.sha256(raw.encode()).hexdigest()[:32] if raw else None

        def _jarvis_get(self, parsed):
            if jarvis is None:
                return self._json(404, {"error": "Quadrahelm not configured"})
            query = parse_qs(parsed.query, max_num_fields=4)
            if parsed.path == "/api/jarvis/state":
                state = jarvis.state()
                state["operator"] = self._operator()
                # Display name only (for the greeting); never a credential.
                state["operator_name"] = ((os.environ.get("JARVIS_OPERATOR_NAME") or "")[:40] or None) if state["operator"] else None
                state["voice"] = voice.status() if voice else {"provider": "browser"}
                # The spend meter: today's voice and language-model use on this host.
                assistant = getattr(jarvis, "assistant", None)
                state["spend_today"] = {
                    "voice": voice.usage() if voice and voice.enabled() else None,
                    "assistant": assistant.usage() if assistant else None}
                return self._json(200, state)
            if parsed.path in ("/api/jarvis/events", "/api/jarvis/replay"):
                try:
                    if parsed.path.endswith("events"):
                        after = int((query.get("after") or ["0"])[0])
                        return self._json(200, {"events": jarvis.events.after(after)})
                    since = float((query.get("since") or ["0"])[0])
                    until = float((query.get("until") or ["1e12"])[0])
                    # One more than is returned, so a window that was cut says so
                    # instead of looking complete (the replay stops where it ends).
                    events = jarvis.events.window(since, until, limit=REPLAY_WINDOW + 1)
                    return self._json(200, {"events": events[:REPLAY_WINDOW],
                                            "truncated": len(events) > REPLAY_WINDOW})
                except ValueError:
                    return self._json(400, {"error": "bad cursor"})
            if parsed.path == "/api/jarvis/stream":
                return self._stream()
            if parsed.path == "/api/jarvis/memory":
                ids = re.findall(r"\d+", os.environ.get("LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS", ""))
                return self._json(200, jarvis.memory({int(i) for i in ids}))
            if parsed.path == "/api/jarvis/projects":
                if not self._operator():
                    return self._json(401, {"error": "administrator sign-in required"})
                if jarvis.missions is None:
                    return self._json(404, {"error": "missions are switched off on this host"})
                return self._json(200, {"projects": jarvis.missions.projects()})
            if parsed.path in ("/api/jarvis/github/repositories", "/api/jarvis/projects/suggestions"):
                # Connect GitHub and "Quadrahelm suggests": GitHub reads only, operator only.
                if not self._operator():
                    return self._json(401, {"error": "administrator sign-in required"})
                if jarvis.missions is None:
                    return self._json(404, {"error": "missions are switched off on this host"})
                from .jarvis_missions import MissionsError, TenantError
                try:
                    if parsed.path.endswith("repositories"):
                        return self._json(200, jarvis.missions.repositories())
                    inst = (query.get("installation") or [""])[0]
                    return self._json(200, jarvis.missions.suggestions(
                        int(inst) if inst else None, (query.get("repository") or [""])[0]))
                except MissionsError as exc:
                    return self._json(exc.status, {"error": str(exc)})
                except TenantError as exc:
                    return self._json(403, {"error": str(exc)})
                except ValueError:
                    return self._json(400, {"error": "installation and repository required"})
                except Exception as exc:
                    return self._json(502, {"error": "GitHub read failed: " + type(exc).__name__})
            if parsed.path in ("/api/jarvis/missions", "/api/jarvis/mission"):
                if not self._operator():
                    return self._json(401, {"error": "administrator sign-in required"})
                missions = jarvis.missions
                if missions is None:
                    return self._json(404, {"error": "missions are switched off on this host"})
                if parsed.path.endswith("missions"):
                    return self._json(200, missions.status())
                try:
                    found = missions.get(int((query.get("installation") or ["0"])[0]),
                                         (query.get("id") or [""])[0])
                except ValueError:
                    found = None
                return self._json(200, found) if found else self._json(404, {"error": "no such mission"})
            return self._json(404, {"error": "not found"})

        def _stream(self):
            if not STREAMS.acquire(blocking=False):
                return self._json(503, {"error": "too many live streams"})
            try:
                return self._stream_events()
            finally:
                STREAMS.release()

        def _stream_events(self):
            """Server-sent events: resumes after Last-Event-ID, closes after
            about a minute (the browser reconnects), heartbeats every 15 s."""
            try:
                last = int(self.headers.get("Last-Event-ID") or
                           (parse_qs(urlsplit(self.path).query).get("after") or ["0"])[0])
            except ValueError:
                last = 0
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            deadline = time.monotonic() + 60
            try:
                self.wfile.write(b"retry: 3000\n\n")
                while time.monotonic() < deadline:
                    batch = jarvis.events.after(last, 200)
                    for event in batch:
                        last = event["seq"]
                        self.wfile.write(f"id: {last}\nevent: jarvis\ndata: ".encode()
                                         + json.dumps(event, ensure_ascii=False).encode() + b"\n\n")
                    if not batch:
                        self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    with jarvis.events.changed:
                        jarvis.events.changed.wait(15)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            self.close_connection = True
            return None

        def _missions_post(self, path, body):
            from .jarvis_missions import MissionsError, TenantError
            if not self._operator():
                return self._json(401, {"error": "administrator sign-in required"})
            missions = jarvis.missions
            if missions is None:
                return self._json(404, {"error": "missions are switched off on this host"})
            try:
                actor = "administrator via Quadrahelm"
                if path.endswith("sync"):
                    return self._json(200, missions.sync(actor))
                inst = body.get("installation")
                if path.endswith("projects/connect"):
                    return self._json(200, missions.connect(body.get("repositories"), actor))
                if path.endswith("projects/start-suggested"):
                    return self._json(200, missions.start_suggested(
                        int(inst) if inst else None, str(body.get("repository") or ""),
                        body.get("tasks"), actor))
                if path.endswith("projects/suggest"):
                    return self._json(200, missions.suggest(int(inst) if inst else None,
                                                            str(body.get("repository") or ""), actor))
                if path.endswith("projects/remove"):
                    return self._json(200, missions.remove(int(inst) if inst else None,
                                                           str(body.get("repository") or ""), actor))
                if path.endswith("projects/settings"):
                    changes = body.get("settings")
                    if not isinstance(changes, dict):
                        return self._json(400, {"error": "settings required"})
                    return self._json(200, missions.set_project(int(inst) if inst else None,
                                                                str(body.get("repository") or ""),
                                                                changes, actor))
                if path.endswith("missions/start"):
                    tasks = body.get("tasks")
                    if tasks is not None and not (isinstance(tasks, list) and len(tasks) <= 50):
                        return self._json(400, {"error": "tasks must be a list"})
                    return self._json(200, missions.start(int(inst), str(body.get("id") or ""),
                                                          tasks, actor))
                if path.endswith("missions/stop"):
                    return self._json(200, missions.stop(int(inst), str(body.get("id") or ""), actor))
                return self._json(200, missions.plan(int(inst) if inst else None,
                                                     str(body.get("repository") or ""),
                                                     str(body.get("text") or ""),
                                                     "administrator via Quadrahelm"))
            except MissionsError as exc:
                return self._json(exc.status, {"error": str(exc)})
            except TenantError as exc:
                return self._json(403, {"error": str(exc)})
            except (ValueError, TypeError):
                return self._json(400, {"error": "installation and repository required"})
            except Exception as exc:
                return self._json(502, {"error": "GitHub read failed: " + type(exc).__name__})

        def _jarvis_post(self, path):
            if jarvis is None:
                return self._json(404, {"error": "Quadrahelm not configured"})
            if not self._trusted() or self.headers.get("X-Requested-With") != "ledgerslab-admin":
                return self._json(403, {"error": "untrusted request origin"})
            if hosting is not None and not self._signed_in():
                return self._json(401, {"error": "sign in required"})
            if path.startswith("/api/jarvis/voice/") and not self._operator():
                return self._json(401, {"error": "administrator sign-in required for voice"})
            if path == "/api/jarvis/voice/transcribe":
                if voice is None:
                    return self._json(409, {"error": "voice not configured"})
                try:
                    data = self._body(10 * 1024 * 1024 + 1)
                    return self._json(200, {"text": voice.transcribe(self.headers.get("Content-Type"), data)})
                except ValueError:
                    return self._json(413, {"error": "clip too large"})
                except Exception as exc:
                    return self._json(getattr(exc, "status", 502), {"error": str(exc)[:200]})
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._json(415, {"error": "JSON required"})
            try:
                body = json.loads(self._body(65536))
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                return self._json(400, {"error": "malformed request"})
            if path == "/api/jarvis/voice/speak":
                if voice is None:
                    return self._json(409, {"error": "voice not configured"})
                try:
                    audio = voice.speak(str(body.get("text") or ""))
                except Exception as exc:
                    return self._json(getattr(exc, "status", 502), {"error": str(exc)[:200]})
                return self._reply(200, "audio/mpeg", audio)
            if path in ("/api/jarvis/missions/plan", "/api/jarvis/missions/sync",
                        "/api/jarvis/missions/start", "/api/jarvis/missions/stop",
                        "/api/jarvis/projects/settings", "/api/jarvis/projects/suggest",
                        "/api/jarvis/projects/remove", "/api/jarvis/projects/connect",
                        "/api/jarvis/projects/start-suggested"):
                return self._missions_post(path, body)
            if path == "/api/jarvis/command":
                from .jarvis_commands import respond
                context = body.get("context") if isinstance(body.get("context"), dict) else {}
                context = {k: str(v)[:200] for k, v in context.items()
                           if k in ("selected", "last_subject", "project", "view",
                                    "activity_window", "activity_project") and v}
                return self._json(200, respond(jarvis, str(body.get("text") or ""), context,
                                               can_write=self._operator(),
                                               name=os.environ.get("JARVIS_OPERATOR_NAME") or None,
                                               owner=self._caller(),
                                               attachment=body.get("attachment")))
            if path == "/api/jarvis/confirm":
                if not self._operator():
                    return self._json(401, {"error": "administrator sign-in required"})
                try:
                    result = jarvis.execute(str(body.get("token") or ""), str(body.get("reason") or "")[:300],
                                            owner=self._caller())
                except PermissionError as exc:
                    return self._json(403, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    return self._json(502, {"ok": False, "error": "The action failed and was not confirmed: "
                                            + type(exc).__name__ + " " + str(exc)[:160]})
                threading.Thread(target=jarvis.poll, daemon=True).start()
                return self._json(200, result)
            return self._json(404, {"error": "not found"})

        def _login(self, path):
            if not self._trusted() or self.headers.get("X-Requested-With") != "ledgerslab-admin":
                return self._json(403, {"error": "untrusted request origin"})
            flags = "; HttpOnly; SameSite=Strict; Path=/" + ("; Secure" if hosting["secure"] else "")
            extra = []
            if path == "/logout":
                cookie = f"{SESSION_COOKIE}=; Max-Age=0" + flags
                if team is not None:
                    who = team["sessions"].read(self.headers.get("Cookie"))
                    team["sessions"].end((who or {}).get("sid"))
                    extra.append(f"{TEAM_COOKIE}=; Max-Age=0" + flags)
            else:
                try:
                    token = json.loads(self._body(4096)).get("token")
                except (ValueError, AttributeError):
                    return self._json(400, {"error": "malformed request"})
                verdict = hosting["auth"].check(token if isinstance(token, str) else None)
                if verdict != "ok":
                    status = {"unconfigured": 503, "locked": 429}.get(verdict, 401)
                    return self._json(status, {"error": "sign-in refused"})
                cookie = f"{SESSION_COOKIE}={hosting['session'].issue()}; Max-Age=43200" + flags
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Set-Cookie", cookie)
            for more in extra:
                self.send_header("Set-Cookie", more)
            self.end_headers()
            self.wfile.write(body)
            return None

        def _ingest(self):
            """Signed ledger rows from a GitHub Actions run (no session)."""
            importer = hosting.get("importer")
            if importer is None:
                return self._json(503, {"error": "ingest not configured"})
            try:
                body = self._body(MAX_INGEST_BYTES)
            except ValueError:
                return self._json(413, {"error": "payload size"})
            if not verify_body(hosting.get("ingest_secret") or b"", body,
                               self.headers.get("X-Ledgerslab-Signature")):
                return self._json(401, {"error": "signature"})
            try:
                data = json.loads(body)
                result = importer.import_export(data, str(data.get("source") or "")[:200])
            except (ValueError, TypeError, KeyError, sqlite3.Error):
                return self._json(400, {"error": "malformed ledger export"})
            return self._json(200, result)

    return Handler


def public_hosts(value) -> set[str]:
    """The public hostnames to accept, from one name or a comma-separated
    list (for example a custom domain plus Render's own hostname, so both
    work while a domain is switched over). Blank entries are ignored."""
    if not value:
        return set()
    return {part.strip().lower() for part in str(value).split(",") if part.strip()}


def serve_tower(tower, host="127.0.0.1", port=8080, centre=None, hosting=None,
                public_host=None, jarvis=None, voice=None):
    if host not in {"127.0.0.1", "localhost"} and hosting is None:
        raise ValueError("Control Tower must listen on loopback unless hosted with sign-in")
    # Exact Host allow-list protects against DNS rebinding. Hosted mode adds
    # the public hostname (e.g. Render's RENDER_EXTERNAL_HOSTNAME).
    allowed_hosts = {"localhost", "127.0.0.1", host.lower()} | public_hosts(public_host)
    with ThreadingHTTPServer((host, port), make_handler(tower, allowed_hosts, centre,
                                                        hosting, jarvis, voice)) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


SETUP_PAGE = """<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Quadrahelm · setup needed</title>
<link rel="stylesheet" href="/admin.css"></head><body><header class="bar"><div class="brand">
<div><svg class="ll-logo" width="151.72" height="26" viewBox="0 0 210.068 36" role="img" aria-label="Ledger’s Lab"><g fill="currentColor"><rect x="0" y="0" width="24" height="10"/><rect x="26" y="0" width="10" height="24"/><rect x="12" y="26" width="24" height="10"/><rect x="0" y="12" width="10" height="24"/><path d="M51.59463087248322 29.0V7.0H55.58120805369128V25.66308724832215H65.28187919463087V29.0ZM73.96080536912751 29.324832214765102Q71.48026845637584 29.324832214765102 69.67892617449664 28.283892617449666Q67.87758389261745 27.242953020134227 66.91046979865772 25.338255033557047Q65.94335570469799 23.433557046979864 65.94335570469799 20.8496644295302Q65.94335570469799 18.29530201342282 66.90308724832215 16.368456375838925Q67.86281879194631 14.441610738255033 69.60510067114095 13.363758389261745Q71.34738255033557 12.285906040268458 73.70979865771812 12.285906040268458Q75.23060402684564 12.285906040268458 76.59637583892618 12.773154362416108Q77.96214765100672 13.260402684563758 79.0178523489933 14.279194630872482Q80.07355704697987 15.297986577181208 80.67892617449664 16.870469798657716Q81.28429530201342 18.442953020134226 81.28429530201342 20.613422818791946V21.824161073825504H69.79704697986577Q69.85610738255033 23.138255033557048 70.32859060402684 24.09798657718121Q70.84536912751678 25.175838926174496 71.79771812080537 25.736912751677853Q72.75006711409397 26.29798657718121 74.01986577181208 26.29798657718121Q74.84671140939598 26.29798657718121 75.53328859060403 26.06174496644295Q76.21986577181208 25.825503355704697 76.71449664429531 25.345637583892618Q77.20912751677852 24.86577181208054 77.47489932885907 24.157046979865772L81.10711409395974 24.58523489932886Q80.75275167785234 26.01744966442953 79.80040268456375 27.087919463087246Q78.84805369127517 28.158389261744965 77.3641610738255 28.741610738255034Q75.88026845637584 29.324832214765102 73.96080536912751 29.324832214765102ZM69.81181208053691 19.210738255033558H77.50442953020135Q77.4158389261745 18.28053691275168 77.10577181208053 17.52751677852349Q76.67758389261745 16.493959731543626 75.83597315436242 15.903355704697987Q74.99436241610738 15.312751677852349 73.73932885906041 15.312751677852349Q72.48429530201342 15.312751677852349 71.59838926174496 15.903355704697987Q70.7124832214765 16.493959731543626 70.25476510067114 17.483221476510067Q69.88563758389262 18.28053691275168 69.81181208053691 19.210738255033558ZM88.70818791946309 29.29530201342282Q86.77395973154361 29.29530201342282 85.23100671140938 28.298657718120808Q83.68805369127516 27.302013422818792 82.8021476510067 25.397315436241612Q81.91624161073825 23.49261744966443 81.91624161073825 20.775838926174497Q81.91624161073825 18.01476510067114 82.82429530201341 16.1248322147651Q83.73234899328858 14.234899328859061 85.26791946308724 13.26040268456376Q86.8034899328859 12.285906040268458 88.70818791946309 12.285906040268458Q90.16993288590604 12.285906040268458 91.10013422818791 12.773154362416108Q92.03033557046979 13.260402684563758 92.58402684563757 13.946979865771812Q93.13771812080536 14.633557046979865 93.43302013422819 15.224161073825503H93.59543624161073V7.0H97.46389261744966V29.0H93.66926174496643V26.386577181208054H93.43302013422819Q93.12295302013422 26.99194630872483 92.56187919463086 27.663758389261744Q92.0008053691275 28.335570469798657 91.07060402684563 28.81543624161074Q90.14040268456375 29.29530201342282 88.70818791946309 29.29530201342282ZM89.78604026845638 26.106040268456375Q91.0263087248322 26.106040268456375 91.89006711409395 25.434228187919462Q92.7538255033557 24.76241610738255 93.21154362416107 23.559060402684565Q93.66926174496643 22.355704697986578 93.66926174496643 20.761073825503356Q93.66926174496643 19.151677852348993 93.21892617449663 17.963087248322147Q92.76859060402684 16.774496644295304 91.9048322147651 16.124832214765103Q91.04107382550335 15.4751677852349 89.78604026845638 15.4751677852349Q88.5014765100671 15.4751677852349 87.63033557046978 16.154362416107382Q86.75919463087247 16.833557046979866 86.32362416107381 18.029530201342283Q85.88805369127516 19.225503355704696 85.88805369127516 20.761073825503356Q85.88805369127516 22.296644295302013 86.33100671140939 23.50738255033557Q86.77395973154361 24.71812080536913 87.63771812080536 25.412080536912754Q88.5014765100671 26.106040268456375 89.78604026845638 26.106040268456375ZM106.73342281879194 35.526174496644295Q103.58845637583892 35.526174496644295 101.78711409395972 34.30805369127516Q99.98577181208051 33.08993288590604 99.46899328859058 31.36241610738255L102.95355704697985 30.506040268456374Q103.1897986577181 30.993288590604028 103.64751677852348 31.47315436241611Q104.10523489932885 31.95302013422819 104.87302013422817 32.270469798657714Q105.6408053691275 32.587919463087246 106.80724832214764 32.587919463087246Q108.46093959731542 32.587919463087246 109.54617449664428 31.783221476510064Q110.63140939597314 30.978523489932886 110.63140939597314 29.16241610738255V26.04697986577181H110.40993288590603Q110.12939597315435 26.63758389261745 109.55355704697985 27.26510067114094Q108.97771812080535 27.892617449664428 108.0401342281879 28.328187919463087Q107.10255033557046 28.763758389261746 105.67033557046979 28.763758389261746Q103.78040268456374 28.763758389261746 102.2374496644295 27.86308724832215Q100.69449664429528 26.962416107382552 99.78644295302013 25.1758389261745Q98.87838926174496 23.389261744966444 98.87838926174496 20.702013422818794Q98.87838926174496 17.98523489932886 99.78644295302013 16.110067114093958Q100.69449664429528 14.234899328859061 102.24483221476508 13.26040268456376Q103.79516778523488 12.285906040268458 105.69986577181207 12.285906040268458Q107.14684563758388 12.285906040268458 108.0918120805369 12.773154362416108Q109.03677852348991 13.260402684563758 109.59785234899327 13.946979865771812Q110.15892617449663 14.633557046979865 110.46899328859058 15.224161073825503H110.67570469798656V12.49261744966443H114.47033557046979V29.265771812080537Q114.47033557046979 31.377181208053692 113.4663087248322 32.76510067114094Q112.46228187919462 34.153020134228186 110.7126174496644 34.83959731543624Q108.96295302013421 35.526174496644295 106.73342281879194 35.526174496644295ZM106.7629530201342 25.70738255033557Q108.62335570469797 25.70738255033557 109.63476510067113 24.371140939597318Q110.64617449664428 23.034899328859062 110.64617449664428 20.67248322147651Q110.64617449664428 19.107382550335572 110.20322147651005 17.940939597315438Q109.76026845637583 16.774496644295304 108.8891275167785 16.124832214765103Q108.01798657718119 15.4751677852349 106.7629530201342 15.4751677852349Q105.46362416107381 15.4751677852349 104.5924832214765 16.154362416107382Q103.72134228187917 16.833557046979866 103.28577181208053 18.00738255033557Q102.85020134228186 19.181208053691275 102.85020134228186 20.67248322147651Q102.85020134228186 22.178523489932886 103.29315436241609 23.31543624161074Q103.73610738255032 24.45234899328859 104.6146308724832 25.07986577181208Q105.49315436241609 25.70738255033557 106.7629530201342 25.70738255033557ZM123.88751677852348 29.324832214765102Q121.4069798657718 29.324832214765102 119.60563758389262 28.283892617449666Q117.80429530201341 27.242953020134227 116.83718120805369 25.338255033557047Q115.87006711409396 23.433557046979864 115.87006711409396 20.8496644295302Q115.87006711409396 18.29530201342282 116.82979865771811 16.368456375838925Q117.78953020134227 14.441610738255033 119.5318120805369 13.363758389261745Q121.27409395973153 12.285906040268458 123.63651006711409 12.285906040268458Q125.1573154362416 12.285906040268458 126.52308724832214 12.773154362416108Q127.88885906040268 13.260402684563758 128.94456375838925 14.279194630872482Q130.00026845637584 15.297986577181208 130.60563758389262 16.870469798657716Q131.2110067114094 18.442953020134226 131.2110067114094 20.613422818791946V21.824161073825504H119.72375838926173Q119.7828187919463 23.138255033557048 120.2553020134228 24.09798657718121Q120.77208053691274 25.175838926174496 121.72442953020133 25.736912751677853Q122.67677852348993 26.29798657718121 123.94657718120804 26.29798657718121Q124.77342281879194 26.29798657718121 125.46 26.06174496644295Q126.14657718120804 25.825503355704697 126.64120805369126 25.345637583892618Q127.13583892617449 24.86577181208054 127.40161073825503 24.157046979865772L131.0338255033557 24.58523489932886Q130.6794630872483 26.01744966442953 129.7271140939597 27.087919463087246Q128.77476510067112 28.158389261744965 127.29087248322146 28.741610738255034Q125.80697986577181 29.324832214765102 123.88751677852348 29.324832214765102ZM119.73852348993287 19.210738255033558H127.4311409395973Q127.34255033557046 18.28053691275168 127.0324832214765 17.52751677852349Q126.60429530201341 16.493959731543626 125.76268456375837 15.903355704697987Q124.92107382550334 15.312751677852349 123.66604026845636 15.312751677852349Q122.41100671140939 15.312751677852349 121.52510067114093 15.903355704697987Q120.63919463087248 16.493959731543626 120.1814765100671 17.483221476510067Q119.81234899328858 18.28053691275168 119.73852348993287 19.210738255033558ZM132.551677852349 29.0V12.49261744966443H136.31677852348994V15.268456375838927H136.49395973154364Q136.93691275167785 13.821476510067114 138.04429530201344 13.046308724832215Q139.151677852349 12.271140939597316 140.56912751677854 12.271140939597316Q140.8791946308725 12.271140939597316 141.28523489932888 12.300671140939597Q141.69127516778525 12.330201342281878 141.9570469798658 12.374496644295302V15.947651006711409Q141.70604026845638 15.859060402684564 141.1744966442953 15.8Q140.64295302013423 15.740939597315437 140.15570469798658 15.740939597315437Q139.0778523489933 15.740939597315437 138.23624161073826 16.198657718120806Q137.39463087248322 16.656375838926174 136.91476510067116 17.453691275167785Q136.43489932885907 18.251006711409396 136.43489932885907 19.314093959731544V29.0ZM155.68563758389263 16.877852348993287 152.15677852348995 17.246979865771813Q151.9353020134228 16.43489932885906 151.19704697986577 15.807382550335571Q150.45879194630874 15.17986577181208 149.1151677852349 15.17986577181208Q147.90442953020136 15.17986577181208 147.08496644295303 15.711409395973156Q146.2655033557047 16.24295302013423 146.2655033557047 17.06979865771812Q146.2655033557047 17.79328859060403 146.80442953020133 18.258389261744966Q147.34335570469798 18.723489932885904 148.59838926174496 19.004026845637583L151.41852348993288 19.594630872483222Q153.73664429530203 20.081879194630872 154.88832214765102 21.189261744966444Q156.04 22.296644295302013 156.04 24.053691275167786Q156.04 25.604026845637584 155.1393288590604 26.8Q154.2386577181208 27.995973154362417 152.65140939597316 28.66040268456376Q151.06416107382552 29.324832214765102 148.9970469798658 29.324832214765102Q145.97020134228188 29.324832214765102 144.13194630872482 28.047651006711412Q142.2936912751678 26.770469798657718 141.92456375838927 24.496644295302012L145.7191946308725 24.14228187919463Q145.97020134228188 25.249664429530203 146.8191946308725 25.818120805369126Q147.6681879194631 26.386577181208054 148.9970469798658 26.386577181208054Q150.38496644295302 26.386577181208054 151.22657718120806 25.818120805369126Q152.0681879194631 25.249664429530203 152.0681879194631 24.42281879194631Q152.0681879194631 23.034899328859062 149.85342281879196 22.53288590604027L147.03328859060403 21.94228187919463Q144.65610738255035 21.4255033557047 143.5191946308725 20.266442953020135Q142.38228187919464 19.107382550335572 142.38228187919464 17.30604026845638Q142.38228187919464 15.770469798657718 143.22389261744968 14.648322147651006Q144.0655033557047 13.526174496644295 145.57154362416105 12.906040268456376Q147.07758389261744 12.285906040268458 149.05610738255035 12.285906040268458Q151.9648322147651 12.285906040268458 153.62590604026846 13.533557046979865Q155.28697986577183 14.781208053691275 155.68563758389263 16.877852348993287ZM163.15087248322146 29.0V7.0H167.13744966442954V25.66308724832215H176.83812080536913V29.0ZM182.96268456375842 29.33959731543624Q181.38281879194633 29.33959731543624 180.12778523489936 28.771140939597316Q178.87275167785236 28.20268456375839 178.14926174496645 27.095302013422817Q177.42577181208054 25.98791946308725 177.42577181208054 24.363758389261747Q177.42577181208054 22.975838926174497 177.94255033557047 22.06040268456376Q178.4593288590604 21.14496644295302 179.35261744966442 20.598657718120805Q180.24590604026847 20.05234899328859 181.36805369127518 19.76442953020134Q182.4902013422819 19.476510067114095 183.6861744966443 19.358389261744968Q185.14791946308725 19.195973154362417 186.04859060402686 19.07785234899329Q186.94926174496646 18.95973154362416 187.35530201342283 18.69395973154362Q187.7613422818792 18.428187919463088 187.7613422818792 17.86711409395973V17.79328859060403Q187.7613422818792 16.597315436241608 187.05261744966444 15.932885906040267Q186.34389261744968 15.268456375838927 184.9855033557047 15.268456375838927Q183.55328859060404 15.268456375838927 182.7190604026846 15.888590604026847Q181.8848322147651 16.508724832214767 181.58953020134228 17.3503355704698L177.97208053691276 16.833557046979866Q178.40026845637584 15.32751677852349 179.3895302013423 14.316107382550335Q180.37879194630875 13.304697986577182 181.80362416107386 12.79530201342282Q183.22845637583893 12.285906040268458 184.95597315436243 12.285906040268458Q186.1371812080537 12.285906040268458 187.31838926174498 12.559060402684565Q188.49959731543626 12.832214765100673 189.48885906040272 13.481879194630874Q190.47812080536914 14.131543624161074 191.0687248322148 15.224161073825503Q191.65932885906042 16.316778523489933 191.65932885906042 17.955704697986576V29.0H187.92375838926176V26.726174496644294H187.80563758389263Q187.45127516778524 27.405369127516778 186.8089932885906 28.003355704697988Q186.166711409396 28.601342281879194 185.2143624161074 28.970469798657717Q184.2620134228188 29.33959731543624 182.96268456375842 29.33959731543624ZM183.95194630872484 26.4751677852349Q185.13315436241612 26.4751677852349 185.9895302013423 26.010067114093957Q186.84590604026846 25.54496644295302 187.31838926174498 24.76979865771812Q187.7908724832215 23.99463087248322 187.7908724832215 23.079194630872482V21.14496644295302Q187.59892617449665 21.29261744966443 187.17073825503357 21.418120805369128Q186.74255033557048 21.543624161073826 186.19624161073827 21.64697986577181Q185.64993288590605 21.7503355704698 185.12577181208056 21.824161073825504Q184.60161073825506 21.897986577181207 184.2177181208054 21.94228187919463Q183.34657718120806 22.06040268456376 182.66000000000003 22.333557046979866Q181.97342281879196 22.606711409395974 181.57476510067116 23.079194630872486Q181.17610738255036 23.551677852348995 181.17610738255036 24.30469798657718Q181.17610738255036 25.38255033557047 181.95865771812083 25.928859060402687Q182.74120805369128 26.4751677852349 183.95194630872484 26.4751677852349ZM202.53825503355705 29.29530201342282Q201.13557046979867 29.29530201342282 200.1979865771812 28.81543624161074Q199.26040268456376 28.335570469798657 198.69194630872482 27.663758389261744Q198.12348993288592 26.99194630872483 197.8281879194631 26.386577181208054H197.59194630872486V29.0H193.78255033557048V7.0H197.66577181208055V15.224161073825503H197.8281879194631Q198.12348993288592 14.633557046979865 198.66979865771813 13.946979865771812Q199.21610738255035 13.260402684563758 200.1536912751678 12.773154362416108Q201.09127516778526 12.285906040268458 202.5530201342282 12.285906040268458Q204.45771812080537 12.285906040268458 205.99328859060404 13.26040268456376Q207.52885906040268 14.234899328859061 208.43691275167785 16.1248322147651Q209.34496644295302 18.01476510067114 209.34496644295302 20.775838926174497Q209.34496644295302 23.49261744966443 208.45906040268457 25.397315436241612Q207.57315436241612 27.302013422818792 206.03020134228188 28.298657718120808Q204.48724832214765 29.29530201342282 202.53825503355705 29.29530201342282ZM201.4751677852349 26.106040268456375Q202.75973154362418 26.106040268456375 203.62348993288592 25.412080536912754Q204.48724832214765 24.71812080536913 204.9302013422819 23.50738255033557Q205.37315436241613 22.296644295302013 205.37315436241613 20.761073825503356Q205.37315436241613 19.225503355704696 204.9302013422819 18.029530201342283Q204.48724832214765 16.833557046979866 203.63087248322148 16.154362416107382Q202.7744966442953 15.4751677852349 201.4751677852349 15.4751677852349Q200.22013422818793 15.4751677852349 199.35637583892617 16.124832214765103Q198.49261744966444 16.774496644295304 198.04228187919466 17.963087248322147Q197.59194630872486 19.151677852348993 197.59194630872486 20.761073825503356Q197.59194630872486 22.355704697986578 198.04228187919466 23.559060402684565Q198.49261744966444 24.76241610738255 199.36375838926176 25.434228187919462Q200.23489932885906 26.106040268456375 201.4751677852349 26.106040268456375Z"/></g><defs><filter id="ll-core-glow" x="-400%" y="-400%" width="900%" height="900%" color-interpolation-filters="sRGB"><feMorphology in="SourceAlpha" operator="dilate" radius="3.2" result="d1"/><feGaussianBlur in="d1" stdDeviation="5.58" result="b1"/><feFlood flood-color="#7B93FF" flood-opacity="0.86"/><feComposite in2="b1" operator="in" result="g1"/><feMorphology in="SourceAlpha" operator="dilate" radius="1.84" result="d0"/><feGaussianBlur in="d0" stdDeviation="2.08" result="b0"/><feFlood flood-color="#7B93FF" flood-opacity="1"/><feComposite in2="b0" operator="in" result="g0"/><feMerge><feMergeNode in="g1"/><feMergeNode in="g0"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs><rect class="ll-core" x="14" y="14" width="8" height="8" fill="#7B93FF" filter="url(#ll-core-glow)"/></svg><small>Quadrahelm</small></div></div></header>
<section class="login"><h1>Setup needed</h1><p>This Quadrahelm host is running but locked: it shows no data and accepts
no commands until the administrator adds these settings to the host environment, then redeploys.</p>
<ul>{items}</ul><p class="hint">Values are never shown here. See docs/jarvis.md and docs/hosting.md.</p></section></body></html>"""


def serve_setup(port, missing, public_host=None):
    """Hosted mode without its required settings: instead of exiting (and
    crash-looping), serve one static page naming the missing settings.
    No data, no APIs, no controls."""
    allowed = {"localhost", "127.0.0.1"} | public_hosts(public_host)
    items = "".join(f"<li><code>{re.sub(r'[^A-Z0-9_]', '', name)}</code></li>" for name in missing)
    page = SETUP_PAGE.replace("{items}", items).encode()

    class Setup(BaseHTTPRequestHandler):
        server_version = "ControlTower"

        def log_message(self, fmt, *args):
            return

        def _send(self, status, kind, body):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'self'; img-src 'self'; "
                             "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if self.headers.get("Host", "").partition(":")[0].lower() not in allowed:
                return self._send(403, "application/json", b'{"error": "untrusted host"}')
            if path == "/healthz":
                return self._send(200, "application/json", json.dumps(
                    {"ok": False, "setup_needed": list(missing)}).encode())
            if path in ("/admin.css", "/jarvis-mark.svg"):
                kind = "text/css; charset=utf-8" if path.endswith("css") else "image/svg+xml"
                return self._send(200, kind, (ASSETS / path.lstrip("/")).read_bytes())
            return self._send(503, "text/html; charset=utf-8", page)

        do_POST = do_GET

    with ThreadingHTTPServer(("0.0.0.0", port), Setup) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
