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
from urllib.parse import parse_qs, urlsplit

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
STREAMS = threading.BoundedSemaphore(8)  # concurrent JARVIS event streams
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
                    "fetched_at": None, "invocations": [], "workers": []}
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


def make_handler(tower, allowed_hosts, centre=None, hosting=None, jarvis=None, voice=None):
    """``hosting`` (hosted mode): {"session": SessionAuth, "auth": AdminAuth,
    "importer": LedgerImporter | None, "ingest_secret": bytes, "secure": bool}.
    Every page then requires a signed-in administrator."""
    public = {"/login", "/login.js", "/login.css", "/admin.css", "/jarvis-mark.svg", "/healthz"}
    assets = {
        "/login": ("text/html; charset=utf-8", "login.html"),
        "/login.js": ("text/javascript; charset=utf-8", "login.js"),
        "/login.css": ("text/css; charset=utf-8", "login.css"),
        "/": ("text/html; charset=utf-8", "jarvis.html" if jarvis is not None else "index.html"),
        "/tower": ("text/html; charset=utf-8", "index.html"),
        "/jarvis.css": ("text/css; charset=utf-8", "jarvis.css"),
        "/jarvis.js": ("text/javascript; charset=utf-8", "jarvis.js"),
        "/jarvis-map.js": ("text/javascript; charset=utf-8", "jarvis-map.js"),
        "/jarvis-mark.svg": ("image/svg+xml", "jarvis-mark.svg"),
        "/tower.css": ("text/css; charset=utf-8", "tower.css"),
        "/tower.js": ("text/javascript; charset=utf-8", "tower.js"),
        "/admin": ("text/html; charset=utf-8", "admin.html"),
        "/admin.css": ("text/css; charset=utf-8", "admin.css"),
        "/admin.js": ("text/javascript; charset=utf-8", "admin.js"),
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

        def _signed_in(self):
            return hosting is not None and hosting["session"].valid(self.headers.get("Cookie"))

        def _gate(self, path):
            """Hosted mode: everything but the login page needs a session."""
            if hosting is None or path in public or self._signed_in():
                return True
            if path.startswith("/api/"):
                self._json(401, {"error": "sign in required"})
            else:
                self.send_response(303)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            return False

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
            if not self._trusted():
                return self._json(403, {"error": "untrusted request origin"})
            parsed = urlsplit(self.path)
            if parsed.path == "/healthz":
                return self._json(200, {"ok": True})
            if not self._gate(parsed.path):
                return None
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

        # -- JARVIS ---------------------------------------------------------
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
            return hashlib.sha256(raw.encode()).hexdigest()[:32] if raw else None

        def _jarvis_get(self, parsed):
            if jarvis is None:
                return self._json(404, {"error": "JARVIS not configured"})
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
                    return self._json(200, {"events": jarvis.events.window(since, until)})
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
                actor = "administrator via JARVIS"
                if path.endswith("sync"):
                    return self._json(200, missions.sync(actor))
                inst = body.get("installation")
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
                                                     "administrator via JARVIS"))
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
                return self._json(404, {"error": "JARVIS not configured"})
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
                        "/api/jarvis/projects/remove"):
                return self._missions_post(path, body)
            if path == "/api/jarvis/command":
                from .jarvis_commands import respond
                context = body.get("context") if isinstance(body.get("context"), dict) else {}
                context = {k: str(v)[:200] for k, v in context.items()
                           if k in ("selected", "last_subject", "project", "view") and v}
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
            if path == "/logout":
                cookie = f"{SESSION_COOKIE}=; Max-Age=0" + flags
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
<meta name="viewport" content="width=device-width, initial-scale=1"><title>JARVIS · setup needed</title>
<link rel="stylesheet" href="/admin.css"></head><body><header class="bar"><div class="brand">
<span class="mark" aria-hidden="true"></span><div><strong>Ledger’s Lab</strong><small>JARVIS</small></div></div></header>
<section class="login"><h1>Setup needed</h1><p>This JARVIS host is running but locked: it shows no data and accepts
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
