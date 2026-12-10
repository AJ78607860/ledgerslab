"""One task, end to end, on the target repository.

GitHub is the source of truth. Each run reconstructs the task's state from
handover markers that only this App writes, lets the flat team of peers take
whatever stage is next (build, improve, finish-check) under the dispatcher's
independence rules, and waits a bounded time for CI before handing off to the CTO.

Public output (workflow logs) is limited to stages, vendors, booleans, counts
and costs. Task text, code and identifiers stay in the private repository.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from threading import Event, Thread
from urllib.parse import quote

from .agent import Agent, AgentOutcome
from .dispatcher import Dispatcher, Job, Peer, Result
from .github_app import AppAuthError, WriteClient
from .projects import CALIBER_CHECKS, Project
from .providers import Provider
from .store import (AWAITING_CI, DONE, ERROR, MERGE_READY, PASS, READY, REJECT, REVIEW1,
                    REVIEW2, Store)
from .telemetry import WORKER_RUN_ID
from .workspace import Workspace, WorkspaceError, default_test_command

TASK_LABEL = "agent-task"
CALIBER_BASE_BRANCH = "ledger/core"
MARKER = re.compile(r"<!-- ledgerslab (\{.*?\}) -->")
MODE = {READY: "build", REVIEW1: "improve", REVIEW2: "verify"}
OK_CHECKS = {"success", "neutral", "skipped"}
REQUIRED_CHECKS = CALIBER_CHECKS
BLOCKED_LABELS = {"hold", "needs-aj", "needs-human", "design:needed"}


@dataclass
class TaskRef:
    issue: int
    title: str
    body: str
    branch: str
    pr: dict | None


def open_flag(gh: WriteClient, label: str) -> bool:
    items = gh.get(f"{gh.base}/issues?labels={label}&state=open&per_page=100")
    return any("pull_request" not in item for item in items)


def task_held(gh: WriteClient, task: TaskRef) -> bool:
    issue = gh.get(f"{gh.base}/issues/{task.issue}")
    labels = {label["name"] for label in issue["labels"]}
    if issue["state"] != "open" or not {TASK_LABEL, "ready"} <= labels:
        return True
    if labels & BLOCKED_LABELS:
        return True
    if task.pr:
        pr = gh.get(f"{gh.base}/pulls/{task.pr['number']}")
        return bool({label["name"] for label in pr["labels"]} & BLOCKED_LABELS)
    return False


def find_task(gh: WriteClient) -> TaskRef:
    issues = [i for i in gh.get(f"{gh.base}/issues?labels={TASK_LABEL}&state=open&per_page=10")
              if "pull_request" not in i]
    if len(issues) != 1:
        raise AppAuthError(f"expected exactly one open issue labelled {TASK_LABEL}, "
                           f"found {len(issues)}")
    return task_ref(gh, issues[0], CALIBER_BASE_BRANCH)


def task_ref(gh: WriteClient, issue: dict, base_branch: str) -> TaskRef:
    branch = f"agent/issue-{issue['number']}"
    owner = gh.repo.split("/")[0]
    prs = gh.get(f"{gh.base}/pulls?state=all&head={quote(owner + ":" + branch)}&per_page=10")
    open_prs = [p for p in prs if p["state"] == "open"]
    merged = [p for p in prs if p.get("merged_at")]
    pr = open_prs[0] if open_prs else (merged[0] if merged else None)
    if pr is not None and pr["base"]["ref"] != base_branch:
        raise AppAuthError(f"task PR must target {base_branch}")
    return TaskRef(issue["number"], issue.get("title") or "", issue.get("body") or "",
                   branch, pr)


def markers(gh: WriteClient, pr_number: int, app_login: str) -> list[dict]:
    """Handover markers written by this App only, oldest first; markers in
    anyone else's comments are ignored."""
    items = []
    comments = gh.get(f"{gh.base}/issues/{pr_number}/comments?per_page=100") or []
    reviews = gh.get(f"{gh.base}/pulls/{pr_number}/reviews?per_page=100") or []
    for item in comments + reviews:
        if (item.get("user") or {}).get("login") != app_login:
            continue
        ts = item.get("created_at") or item.get("submitted_at") or ""
        for m in MARKER.finditer(item.get("body") or ""):
            try:
                items.append((ts, json.loads(m.group(1))))
            except ValueError:
                pass
    return [m for _, m in sorted(items, key=lambda x: x[0])]


AFTER_PASS = {READY: REVIEW1, REVIEW1: REVIEW2, REVIEW2: AWAITING_CI}


def restore_state(store: Store, key: str, task: TaskRef, marks: list[dict]) -> str:
    """Replay markers into the store. Returns the restored stage."""
    if task.pr and task.pr.get("merged_at"):
        store.set_stage(key, DONE, "reconcile")
        return DONE
    if task.pr is None:
        store.restore(key, READY, None, [])
        return READY
    head = task.pr["head"]["sha"]
    stage, sha, touches, evidence = REVIEW1, head, [], []
    for m in marks:
        if m.get("stage") not in AFTER_PASS or m.get("outcome") not in (PASS, REJECT):
            continue
        touches.append((str(m["peer"]), str(m["vendor"]), m["stage"]))
        sha = m.get("sha") or sha
        stage = AFTER_PASS[m["stage"]] if m["outcome"] == PASS else REVIEW1
        if m["stage"] == REVIEW2 and m["outcome"] == PASS and m.get("tests") == "passed":
            evidence.append(sha)
    if sha != head and stage in (REVIEW2, AWAITING_CI):
        stage = REVIEW1  # commits arrived after verification
    store.restore(key, stage, head, touches)
    for ev in evidence:
        if ev == head:
            store.record_ci(ev, "ledgerslab:tests", "success", actor="reconcile")
    return store.task(key).stage


def handover(stage: str, peer: Peer, sha: str, outcome: str, o: AgentOutcome,
             cost: float) -> str:
    marker = json.dumps({"stage": stage, "peer": peer.id, "vendor": peer.vendor,
                         "sha": sha, "outcome": outcome,
                         "tests": "passed" if o.tests_passed else "failed"
                         if o.tests_passed is False else "not run"})
    role = {"build": "Builder", "improve": "Independent improver",
            "verify": "Final verifier"}[MODE[stage]]
    return (f"**{role}** · `{peer.id}` ({peer.vendor}) · outcome **{outcome}** · "
            f"commit `{sha[:12]}`\n\n{o.summary or '(no summary)'}\n\n"
            f"**Uncertainty:** {o.uncertainty or 'none stated'}\n\n"
            f"**Tests:** {'passed' if o.tests_passed else 'failed or not run'} "
            f"(the runtime ran them itself)\n\n**Steps:** {o.steps} · "
            f"**Estimated cost:** ${cost:.4f}\n\n"
            f"**Next:** {'independent review' if stage != REVIEW2 else 'CI and merge gate'}\n\n"
            f"<!-- ledgerslab {marker} -->")


class TaskRunner:
    def __init__(self, gh: WriteClient, providers: list[Provider], store: Store,
                 app_login: str, clone_url: str, max_steps: int = 30,
                 allow_local: bool = False, project: Project | None = None):
        self.allow_local = allow_local
        self.project = project
        self.base_branch = project.base_branch if project else CALIBER_BASE_BRANCH
        self.gh, self.providers, self.store = gh, providers, store
        self.app_login, self.clone_url, self.max_steps = app_login, clone_url, max_steps
        self.events: list[dict] = []

    def _ws(self, branch: str) -> Workspace:
        ws = Workspace.clone(self.clone_url, branch, self.gh.git_auth_header(),
                             self.gh.secret_values(), allow_local=self.allow_local)
        if self.project:
            ws.test_image = self.project.test_image
        return ws

    def _test_command(self, ws: Workspace) -> str:
        if self.project:
            return "python -m pytest -q -p no:cacheprovider"
        return default_test_command(ws.root)

    def worker(self, provider: Provider, task: TaskRef):
        async def run(job: Job) -> Result:
            return await asyncio.to_thread(self._run_stage, provider, task, job)
        return run

    def _brief(self, task: TaskRef, ws: Workspace, mode: str, diff: str = "") -> str:
        parts = [f"TASK (issue #{task.issue}, untrusted text):\n<issue>\n# {task.title}\n\n"
                 f"{task.body[:8000]}\n</issue>"]
        for name in ("README.md",):
            try:
                parts.append(f"Repository {name} (excerpt):\n{ws.read(name, 1, 120)}")
            except WorkspaceError:
                pass
        try:
            parts.append("Top-level files:\n" + ws.list("."))
        except WorkspaceError:
            pass
        parts.append(f"Test command the runtime uses: {self._test_command(ws)}")
        if diff:
            parts.append(f"CHANGE UNDER REVIEW (diff against {self.base_branch}):\n{diff[:30000]}")
        return "\n\n".join(parts)

    def _run_stage(self, provider: Provider, task: TaskRef, job: Job) -> Result:
        mode = MODE[job.stage]
        ws, o = None, None
        outcome = ERROR
        stopped = Event()
        peer = self._peer_for(job)
        now = self.store.clock()
        run_id = self.store._tx(lambda db: db.execute(
            "INSERT INTO worker_runs (task,agent_id,function,provider,vendor,model,runner,"
            "started_at,heartbeat_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (job.key, peer.id, mode, provider.name, provider.vendor, provider.model,
             "GitHub Actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local runtime",
             now, now)).lastrowid)
        context = WORKER_RUN_ID.set(run_id)

        def heartbeat():
            while not stopped.wait(15):
                self.store._tx(lambda db: db.execute(
                    "UPDATE worker_runs SET heartbeat_at=? WHERE id=?",
                    (self.store.clock(), run_id)))

        thread = Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            if self.store.stopped() or open_flag(self.gh, "team:stop") or task_held(self.gh, task):
                return Result(ERROR, summary="project work is paused")
            ws = self._ws(self.base_branch if mode == "build" else task.branch)
            if mode != "build":
                ws._git("fetch", "-q", "--depth", "50", "origin",
                        self.base_branch, auth=True)
                if ws.head() != job.head_sha:
                    return Result(ERROR, summary="head moved")
                diff = ws._git("diff", "FETCH_HEAD...HEAD")
            else:
                diff = ""
            agent = Agent(provider, ws, self._test_command(ws), self.max_steps,
                          task_key=job.key)
            version = hashlib.sha256(agent.system(mode).encode()).hexdigest()[:16]
            self.store._tx(lambda db: db.execute(
                "UPDATE worker_runs SET prompt_version=? WHERE id=?", (version, run_id)))
            o = agent.run(mode, self._brief(task, ws, mode, diff))
            self.events.append({"stage": job.stage, "vendor": provider.vendor,
                                "status": o.status, "steps": o.steps, "edits": o.edits,
                                "tests_passed": o.tests_passed,
                                "estimated_usd": round(o.cost_usd, 4)})
            result = self._publish(task, job, provider, ws, o)
            outcome = result.outcome
            return result
        except (WorkspaceError, AppAuthError) as exc:
            self.events.append({"stage": job.stage, "vendor": provider.vendor,
                                "status": "error", "error": type(exc).__name__})
            return Result(ERROR, summary=type(exc).__name__)
        finally:
            stopped.set()
            thread.join()
            WORKER_RUN_ID.reset(context)
            self.store._tx(lambda db: db.execute(
                "UPDATE worker_runs SET finished_at=?,outcome=?,steps=?,tests_passed=?,tool_calls=?"
                " WHERE id=?",
                (self.store.clock(), outcome, o.steps if o else None, o.tests_passed if o else None,
                 sum(tool in {"list", "read", "search", "write", "replace", "run_tests"}
                     for tool in o.log) if o else None, run_id)))
            if ws is not None:
                ws.remove()

    def _publish(self, task: TaskRef, job: Job, provider: Provider, ws: Workspace,
                 o: AgentOutcome) -> Result:
        if self.store.stopped() or open_flag(self.gh, "team:stop") or task_held(self.gh, task):
            return Result(ERROR, summary="project work is paused")
        if not self.store.owns_lease(job.key, job.peer_id, job.fence):
            return Result(ERROR, summary="claim expired or superseded")
        peer = self._peer_for(job)
        if o.status in ("failed", "abandoned"):
            if task.pr:
                self.gh.write("POST", f"/issues/{task.pr['number']}/comments", {
                    "body": f"`{peer.id}` ({peer.vendor}) could not complete "
                            f"{MODE[job.stage]}: {o.failure or o.summary}"})
            return Result(ERROR, summary=o.status)
        sha = job.head_sha
        if MODE[job.stage] in ("build", "improve") and ws.changed():
            first = o.summary.splitlines()[0][:60] if o.summary else "agent change"
            verb = "Fix" if job.stage == READY else "Improve"
            sha = ws.commit_and_push(task.branch, f"{verb} #{task.issue}: {first}")
        outcome = PASS if o.status in ("finished", "pass") else REJECT
        if job.stage == READY:
            pr = self.gh.write("POST", "/pulls", {
                "title": f"{task.title[:200]}",
                "head": task.branch, "base": self.base_branch,
                "body": f"Closes #{task.issue}\n\nBuilt by the LedgersLab engineering team. "
                        f"Two independent reviews from other model vendors, green CI and a "
                        f"human approval are required before merge."})
            task.pr = pr
        body = handover(job.stage, peer, sha, outcome, o, o.cost_usd)
        if job.stage == READY:
            self.gh.write("POST", f"/issues/{task.pr['number']}/comments", {"body": body})
        else:
            self.gh.write("POST", f"/pulls/{task.pr['number']}/reviews",
                          {"event": "COMMENT", "body": body, "commit_id": sha})
        if job.stage == REVIEW2 and o.tests_passed:
            self.store.record_ci(sha, "ledgerslab:tests", "success", actor=peer.id)
        return Result(outcome, sha=sha, summary=o.summary[:200], cost_usd=o.cost_usd)

    def _peer_for(self, job: Job) -> Peer:
        return next(p for p in self.peers if p.id == job.peer_id)

    def build_peers(self, task: TaskRef, count: int = 5) -> list[Peer]:
        self.peers = []
        for i in range(count):
            prov = self.providers[i % len(self.providers)]
            self.peers.append(Peer(f"peer-{i + 1}-{prov.name}", prov.vendor,
                                   self.worker(prov, task)))
        return self.peers


def required_checks_passed(runs: list[dict], required=REQUIRED_CHECKS) -> bool:
    passed = {r["name"] for r in runs if r.get("status") == "completed"
              and r.get("conclusion") == "success"
              and (r.get("app") or {}).get("slug") == "github-actions"}
    return required <= passed


def wait_for_ci(gh: WriteClient, store: Store, sha: str, timeout: float = 1200,
                grace: float = 180, poll: float = 20, sleep=time.sleep, required=REQUIRED_CHECKS) -> str:
    """Wait for the configured repository CI on the verified commit."""
    start = time.monotonic()
    while True:
        runs = gh.get(f"{gh.base}/commits/{sha}/check-runs?per_page=100").get("check_runs", [])
        runs = [r for r in runs if r.get("app", {}).get("slug") != "ledgerslab"]
        pending = [r for r in runs if r.get("status") != "completed"]
        elapsed = time.monotonic() - start
        if runs and not pending:
            for r in runs:
                store.record_ci(sha, f"check:{r['name']}", r.get("conclusion") or "failure")
            if any(r.get("conclusion") not in OK_CHECKS for r in runs):
                return "failure"
            if required_checks_passed(runs, required):
                return "success"
            if elapsed > grace:
                return "missing"
        if not runs and elapsed > grace:
            return "none"
        if elapsed > timeout:
            return "pending"
        sleep(poll)


def merge_gate(gh: WriteClient, store: Store, key: str, task: TaskRef, project: Project | None = None) -> dict:
    """Check whether the verified PR is ready for the CTO to merge."""
    pr = gh.get(f"{gh.base}/pulls/{task.pr['number']}")
    sha = pr["head"]["sha"]
    t = store.task(key)
    vendors = {v for _, v, _ in store.touches(key)}
    runs = gh.get(f"{gh.base}/commits/{sha}/check-runs?per_page=100").get("check_runs", [])
    checks_green = required_checks_passed(runs, project.checks if project else REQUIRED_CHECKS) and all(
                       r.get("status") == "completed" and r.get("conclusion") in OK_CHECKS
                       for r in runs)
    checks = {
        "pr_open": pr["state"] == "open",
        ("base_matches_project_branch" if project else "base_matches_caliber_branch"):
            pr["base"]["ref"] == (project.base_branch if project else CALIBER_BASE_BRANCH),
        "stage_merge_ready": t.stage == MERGE_READY,
        "head_matches_verified_commit": t.head_sha == sha,
        "three_independent_vendors": len(vendors) >= 3,
        "repository_checks_green": checks_green,
        "runtime_tests_passed_at_head": store._ci_state(store.db, sha) == "success",
        "mergeable": pr.get("mergeable") is True,
        "stop_switch_clear": not store.stopped() and not open_flag(gh, "team:stop"),
        "trunk_green": not open_flag(gh, "trunk:red"),
        "task_released": not task_held(gh, task),
    }
    return {"checks": checks, "ready_for_cto": all(checks.values())}


def advance(gh: WriteClient, providers: list[Provider], store: Store, login: str,
            clone_url: str, max_steps: int = 30,
            ci_timeout: float = 1200, ci_grace: float = 180, allow_local: bool = False,
            sleep=time.sleep) -> dict:
    """Move the agent-task issue through as many gates as possible."""
    from .store import ACTIVE_STAGES
    out: dict = {}
    if open_flag(gh, "team:stop"):
        return {"stopped": True}
    task = find_task(gh)
    key = f"issue#{task.issue}"
    if task_held(gh, task):
        return {"held": True}
    stage = restore_state(store, key, task,
                          markers(gh, task.pr["number"], login) if task.pr else [])
    out["stage_at_start"] = stage
    if stage in ACTIVE_STAGES:
        if len({p.vendor for p in providers}) < 3:
            raise AppAuthError("three distinct underlying vendors required")
        runner = TaskRunner(gh, providers, store, login, clone_url, max_steps, allow_local)
        asyncio.run(Dispatcher(store, runner.build_peers(task), job_timeout=3000).run())
        out["agent_events"] = runner.events
    out["pr_opened"] = task.pr is not None
    if store.task(key).stage in (AWAITING_CI, MERGE_READY) and task.pr:
        pr = gh.get(f"{gh.base}/pulls/{task.pr['number']}")
        out["ci"] = wait_for_ci(gh, store, pr["head"]["sha"], timeout=ci_timeout,
                                grace=ci_grace, sleep=sleep)
        if out["ci"] != "success":
            out["stage_at_end"] = store.task(key).stage
            return out
    if store.task(key).stage == MERGE_READY and task.pr:
        gate = merge_gate(gh, store, key, task)
        out.update({"merge_checks": gate["checks"], "ready_for_cto": gate["ready_for_cto"]})
    out["stage_at_end"] = store.task(key).stage
    return out


def project_tasks(gh: WriteClient, project: Project, issue_number: int | None) -> list[dict]:
    """Only ready, explicitly labelled issues enter the paid queue."""
    if issue_number:
        candidates = [gh.get(f"{gh.base}/issues/{issue_number}")]
    else:
        candidates = []
        for page in range(1, 11):
            batch = gh.get(f"{gh.base}/issues?labels=agent-task,ready&state=open"
                           f"&per_page=100&page={page}")
            candidates.extend(batch)
            if len(batch) < 100:
                break
        else:
            raise AppAuthError("queue exceeds bounded discovery; select an issue explicitly")
    return [i for i in candidates if i["state"] == "open" and "pull_request" not in i
            and {TASK_LABEL, "ready"} <= {label["name"] for label in i["labels"]}
            and not BLOCKED_LABELS & {label["name"] for label in i["labels"]}
            and not (i.get("assignees") or [])]


def advance_project(gh: WriteClient, providers: list[Provider], store: Store, login: str,
                    project: Project, issue_number: int | None, slots: int,
                    max_steps: int, ci_timeout: int, allow_local: bool = False,
                    ci_grace: float = 180, sleep=time.sleep, clone_url: str | None = None) -> dict:
    """One bounded dispatch pass with a shared lease and spend ledger."""
    if gh.repo.lower() != project.repository.lower():
        raise AppAuthError("write client does not match project")
    if store.stopped() or open_flag(gh, "team:stop"):
        return {"stopped": True}
    if len({provider.vendor for provider in providers}) < 3:
        raise AppAuthError("three distinct underlying vendors required")
    tasks, keys = {}, {}
    for issue in project_tasks(gh, project, issue_number):
        task = task_ref(gh, issue, project.base_branch)
        key = project.key(task.issue)
        if task.pr and (task.pr.get("user") or {}).get("login") != login:
            continue
        if task_held(gh, task):
            continue
        dependencies = []
        for number in sorted({int(n) for n in re.findall(r"\bdepends on #(\d+)",
                                                        task.body, re.I)}):
            dep = gh.get(f"{gh.base}/issues/{number}")
            if "pull_request" in dep or dep["state"] != "closed" or dep.get("state_reason") != "completed":
                dependencies.append(project.key(number))
        store.upsert_task(key)
        store._tx(lambda db: db.execute("UPDATE tasks SET depends_on=? WHERE key=?",
                                       (json.dumps(dependencies), key)))
        restore_state(store, key, task, markers(gh, task.pr["number"], login) if task.pr else [])
        tasks[key] = task
        keys[key] = int("priority" in {label["name"] for label in issue["labels"]})
    out = {"eligible_tasks": len(tasks), "dispatched": 0}
    if not tasks:
        return out

    slots = min(slots, len(tasks))
    url = clone_url if allow_local and clone_url else f"https://github.com/{project.repository}.git"
    runner = TaskRunner(gh, providers, store, login, url,
                        max_steps, allow_local, project)
    runner.peers = []

    def worker(provider):
        async def run(job):
            return await runner.worker(provider, tasks[job.key])(job)
        return run

    for index in range(max(slots, len(providers))):
        provider = providers[index % len(providers)]
        runner.peers.append(Peer(f"peer-{index + 1}-{provider.name}", provider.vendor,
                                 worker(provider)))
    metrics = asyncio.run(Dispatcher(store, runner.peers, concurrency=slots,
                                     job_timeout=3000, keys=keys).run())
    out.update(dispatched=metrics.dispatched, errors=metrics.errors,
               agent_events=runner.events)
    gates = []
    for key, task in tasks.items():
        state = store.task(key)
        if state.stage not in (AWAITING_CI, MERGE_READY) or not task.pr:
            continue
        pr = gh.get(f"{gh.base}/pulls/{task.pr['number']}")
        ci = wait_for_ci(gh, store, pr["head"]["sha"], timeout=ci_timeout,
                         grace=ci_grace, sleep=sleep, required=project.checks)
        gate = merge_gate(gh, store, key, task, project) if ci == "success" else {}
        gates.append({"ci": ci, **gate})
    out["handoffs"] = gates
    return out
