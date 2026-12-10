"""One task, end to end, on the target repository.

GitHub is the source of truth. Each run reconstructs the task's state from
handover markers that only this App writes, lets the flat team of peers take
whatever stage is next (build, improve, finish-check) under the dispatcher's
independence rules, waits a bounded time for CI, and merges only when every
gate passes, including a human approval while that is required.

Public output (workflow logs) is limited to stages, vendors, booleans, counts
and costs. Task text, code and identifiers stay in the private repository.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass

from .agent import Agent, AgentOutcome
from .dispatcher import Dispatcher, Job, Peer, Result
from .github_app import AppAuthError, WriteClient
from .providers import Provider
from .store import (AWAITING_CI, ERROR, MERGE_READY, PASS, READY, REJECT, REVIEW1,
                    REVIEW2, Store)
from .workspace import Workspace, WorkspaceError, default_test_command

TASK_LABEL = "agent-task"
CALIBER_BASE_BRANCH = "ledger/core"
MARKER = re.compile(r"<!-- ledgerslab (\{.*?\}) -->")
MODE = {READY: "build", REVIEW1: "improve", REVIEW2: "verify"}
OK_CHECKS = {"success", "neutral", "skipped"}


@dataclass
class TaskRef:
    issue: int
    title: str
    body: str
    branch: str
    pr: dict | None


def find_task(gh: WriteClient) -> TaskRef:
    issues = [i for i in gh.get(f"{gh.base}/issues?labels={TASK_LABEL}&state=open&per_page=10")
              if "pull_request" not in i]
    if len(issues) != 1:
        raise AppAuthError(f"expected exactly one open issue labelled {TASK_LABEL}, "
                           f"found {len(issues)}")
    issue = issues[0]
    branch = f"agent/issue-{issue['number']}"
    owner = gh.repo.split("/")[0]
    prs = gh.get(f"{gh.base}/pulls?state=all&head={owner}:{branch}&per_page=10")
    open_prs = [p for p in prs if p["state"] == "open"]
    merged = [p for p in prs if p.get("merged_at")]
    pr = open_prs[0] if open_prs else (merged[0] if merged else None)
    if pr is not None and pr["base"]["ref"] != CALIBER_BASE_BRANCH:
        raise AppAuthError(f"Caliber task PR must target {CALIBER_BASE_BRANCH}")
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
                 allow_local: bool = False):
        self.allow_local = allow_local
        self.gh, self.providers, self.store = gh, providers, store
        self.app_login, self.clone_url, self.max_steps = app_login, clone_url, max_steps
        self.events: list[dict] = []

    def _ws(self, branch: str) -> Workspace:
        return Workspace.clone(self.clone_url, branch, self.gh.git_auth_header(),
                               self.gh.secret_values(), allow_local=self.allow_local)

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
        parts.append(f"Test command the runtime uses: {default_test_command(ws.root)}")
        if diff:
            parts.append(f"CHANGE UNDER REVIEW (diff against {CALIBER_BASE_BRANCH}):\n{diff[:30000]}")
        return "\n\n".join(parts)

    def _run_stage(self, provider: Provider, task: TaskRef, job: Job) -> Result:
        mode = MODE[job.stage]
        ws = None
        try:
            ws = self._ws(CALIBER_BASE_BRANCH if mode == "build" else task.branch)
            if mode != "build":
                ws._git("fetch", "-q", "--depth", "50", "origin",
                        CALIBER_BASE_BRANCH, auth=True)
                if ws.head() != job.head_sha:
                    return Result(ERROR, summary="head moved")
                diff = ws._git("diff", "FETCH_HEAD...HEAD")
            else:
                diff = ""
            agent = Agent(provider, ws, default_test_command(ws.root), self.max_steps,
                          task_key=job.key)
            o = agent.run(mode, self._brief(task, ws, mode, diff))
            self.events.append({"stage": job.stage, "vendor": provider.vendor,
                                "status": o.status, "steps": o.steps, "edits": o.edits,
                                "tests_passed": o.tests_passed,
                                "estimated_usd": round(o.cost_usd, 4), "failure": o.failure})
            return self._publish(task, job, provider, ws, o)
        except (WorkspaceError, AppAuthError) as exc:
            self.events.append({"stage": job.stage, "vendor": provider.vendor,
                                "status": "error", "error": type(exc).__name__})
            return Result(ERROR, summary=type(exc).__name__)
        finally:
            if ws is not None:
                ws.remove()

    def _publish(self, task: TaskRef, job: Job, provider: Provider, ws: Workspace,
                 o: AgentOutcome) -> Result:
        peer = self._peer_for(provider, job)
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
            # The agent branch is the App's own; a build with no PR may replace
            # a branch left by an earlier failed attempt.
            sha = ws.commit_and_push(task.branch, f"{verb} #{task.issue}: {first}",
                                     force=job.stage == READY)
        outcome = PASS if o.status in ("finished", "pass") else REJECT
        if job.stage == READY:
            pr = self.gh.write("POST", "/pulls", {
                "title": f"{task.title[:200]}",
                "head": task.branch, "base": CALIBER_BASE_BRANCH,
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

    def _peer_for(self, provider: Provider, job: Job) -> Peer:
        owner = [e for e in self.store.audit_log(job.key) if e["action"] == "claim"][-1]
        return next(p for p in self.peers if p.id == owner["actor"])

    def build_peers(self, task: TaskRef, count: int = 5) -> list[Peer]:
        self.peers = []
        for i in range(count):
            prov = self.providers[i % len(self.providers)]
            self.peers.append(Peer(f"peer-{i + 1}-{prov.name}", prov.vendor,
                                   self.worker(prov, task)))
        return self.peers


def wait_for_ci(gh: WriteClient, store: Store, sha: str, timeout: float = 1200,
                grace: float = 180, poll: float = 20, sleep=time.sleep) -> str:
    """Record the repository's own checks for ``sha``. If no checks appear
    within ``grace`` seconds the repository has no PR CI, and the runtime's
    own test evidence stands alone."""
    start = time.monotonic()
    while True:
        runs = gh.get(f"{gh.base}/commits/{sha}/check-runs?per_page=100").get("check_runs", [])
        runs = [r for r in runs if r.get("app", {}).get("slug") != "ledgerslab"]
        pending = [r for r in runs if r.get("status") != "completed"]
        elapsed = time.monotonic() - start
        if runs and not pending:
            for r in runs:
                store.record_ci(sha, f"check:{r['name']}", r.get("conclusion") or "failure")
            return "success" if all(r.get("conclusion") in OK_CHECKS for r in runs) else "failure"
        if not runs and elapsed > grace:
            return "none"
        if elapsed > timeout:
            return "pending"
        sleep(poll)


def merge_gate(gh: WriteClient, store: Store, key: str, task: TaskRef,
               require_human: bool) -> dict:
    """Every condition must hold. Returns the checks and whether merged."""
    pr = gh.get(f"{gh.base}/pulls/{task.pr['number']}")
    sha = pr["head"]["sha"]
    t = store.task(key)
    vendors = {v for _, v, _ in store.touches(key)}
    reviews = gh.get(f"{gh.base}/pulls/{pr['number']}/reviews?per_page=100") or []
    runs = gh.get(f"{gh.base}/commits/{sha}/check-runs?per_page=100").get("check_runs", [])
    checks_green = all(r.get("status") == "completed" and r.get("conclusion") in OK_CHECKS
                       for r in runs)
    human_ok = any(r.get("state") == "APPROVED" and r.get("commit_id") == sha
                   and (r.get("user") or {}).get("type") == "User" for r in reviews)
    checks = {
        "pr_open": pr["state"] == "open",
        "base_matches_caliber_branch": pr["base"]["ref"] == CALIBER_BASE_BRANCH,
        "stage_merge_ready": t.stage == MERGE_READY,
        "head_matches_verified_commit": t.head_sha == sha,
        "three_independent_vendors": len(vendors) >= 3,
        "repository_checks_green": checks_green,
        "runtime_tests_passed_at_head": store._ci_state(store.db, sha) == "success",
        "mergeable": pr.get("mergeable") is True,
        "human_approval": human_ok or not require_human,
        "stop_switch_clear": not store.stopped(),
    }
    merged = False
    if all(checks.values()):
        gh.write("PUT", f"/pulls/{pr['number']}/merge",
                 {"sha": sha, "merge_method": "squash"})
        merged = True
        gh.write("POST", f"/issues/{pr['number']}/comments", {
            "body": "Merged by the LedgersLab runtime after independent reviews from "
                    f"{len(vendors)} model vendors, green tests"
                    + (" and a human approval." if require_human else ".")})
    return {"checks": checks, "merged": merged,
            "waiting_for_human": all(v for k, v in checks.items() if k != "human_approval")
            and not checks["human_approval"]}


def advance(gh: WriteClient, providers: list[Provider], store: Store, login: str,
            clone_url: str, require_human: bool = True, max_steps: int = 30,
            ci_timeout: float = 1200, ci_grace: float = 180, allow_local: bool = False,
            sleep=time.sleep) -> dict:
    """Move the agent-task issue through as many gates as possible."""
    from .store import ACTIVE_STAGES
    out: dict = {}
    task = find_task(gh)
    key = f"issue#{task.issue}"
    labels = {lbl["name"] for lbl in gh.get(f"{gh.base}/issues/{task.issue}").get("labels", [])}
    if labels & {"hold", "needs-human"}:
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
        if out["ci"] == "none" and store.task(key).stage == AWAITING_CI:
            out["ci_evidence"] = "runtime tests only (no repository checks reported)"
    if store.task(key).stage == MERGE_READY and task.pr:
        gate = merge_gate(gh, store, key, task, require_human)
        out.update({"merge_checks": gate["checks"], "merged": gate["merged"],
                    "waiting_for_human_approval": gate["waiting_for_human"]})
    out["stage_at_end"] = store.task(key).stage
    return out
