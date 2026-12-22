"""Run one authorised Ledger's Lab task with independent commit-specific review."""
from __future__ import annotations

import dataclasses
import re
import time
from urllib.parse import quote

from .caliber import (MODE, TaskRunner, merge_gate, open_flag, safe_model_text, task_held,
                      task_ref, wait_for_ci)
from . import compete
from .budget import BudgetPolicy, BudgetRefused
from .workspace import HUMAN_REVIEWED, needs_human_review
from .control import FUNCTION_OF_STAGE, ControlBlocked, project_of
from .dispatcher import Job, Peer, Result
from .github_app import AppAuthError
from . import redteam
from .handover import (STAGE_WORDS, handover_notes, MAX_ATTEMPTS, MAX_FINDINGS, MAX_ROUNDS, RECRUIT_ROUNDS, Handover, Journal,
                       approved_issue)
from .store import AWAITING_CI, ERROR, PASS, READY, REDTEAM, REVIEW1, REVIEW2
from .workspace import WorkspaceError

STAGING = "staging"
BIBLE = "docs/AGENTIC_PLATFORM_VISION.md"
PROMOTION_TITLE = "Promote staging to production"


def handoff_vendor(vendors: list[str], blocked: set[str],
                   reassigned_from: set[str]) -> str | None:
    """Prefer fresh independent vendors, preserving configured order within each group."""
    eligible = (v for v in vendors if v not in blocked)
    return min(eligible, key=lambda v: v in reassigned_from, default=None)


def branch_head(gh, branch: str) -> str | None:
    refs = gh.get(f"{gh.base}/git/matching-refs/heads/{quote(branch, safe='')}")
    return next((ref["object"]["sha"] for ref in refs if ref["ref"] == f"refs/heads/{branch}"), None)


def published_head(gh, branch: str, sha: str, sleep=time.sleep, tries: int = 6) -> str | None:
    """GitHub's ref API can lag a push by a few seconds: wait for it to agree."""
    head = None
    for attempt in range(tries):
        head = branch_head(gh, branch)
        if head == sha:
            break
        if attempt + 1 < tries:
            sleep(2 * (attempt + 1))
    return head


def model_text(text: str) -> str:
    """Model output going into public comments or another model's context:
    no HTML comments, no @-mentions, no closing of the wrapping tag."""
    text = safe_model_text(text or "").replace("@", "@\u200b")
    return re.sub(r"<\s*/\s*findings\s*>", "</ findings>", text, flags=re.I)


def checkpoint_branch(issue: int) -> str:
    return f"checkpoint/issue-{int(issue)}"


def checkpoint_for(handoff, vendor: str) -> dict | None:
    """The saved work this attempt may resume: only at the build stage and only
    by the vendor that saved it, never across vendors (independence)."""
    cp = handoff.checkpoint
    return cp if handoff.stage == READY and cp and cp.get("vendor") == vendor else None


class PilotRunner(TaskRunner):
    # The one-task pilot wrote Markdown under docs/ only. Autonomous runs may
    # change anything outside .git/ and .github/; the human merge stays the gate.
    docs_only = True
    settled = False  # the current attempt already signed its outcome
    earlier_failures = ""  # signed reasons earlier builders of this task failed
    reviewer: str | None = None
    staging = False  # autonomous: verified work merges into staging by itself
    revision: str | None = None  # findings when a rejected change is being revised
    builder_notes: list = []  # the last build's signed working notes, for a revision
    last_outcome = None  # this attempt's agent run, for the numbers in its signed record
    checkpoint: dict | None = None  # a failed attempt's saved work this attempt resumes
    resumed: str | None = None      # the checkpoint actually applied to this attempt
    saved: dict | None = None       # the checkpoint this attempt saved when it failed
    rounds: int = 1
    attacks: list = []  # red-team tests that broke earlier versions (signed)
    memory = None             # collective memory (autonomous mode)
    history: list = []        # signed rejections of this task so far
    sleep = staticmethod(time.sleep)
    revision_branch: str | None = None

    def _ws(self, branch):
        # A revision builds on the task branch, not on a fresh base.
        if self.revision is not None and branch == self.base_branch and self.revision_branch:
            branch = self.revision_branch
        ws = super()._ws(branch)
        ws.pilot_docs_only = self.docs_only
        if self.staging:  # autonomous mode works on the runtime's own repository
            from .workspace import is_safeguard
            ws.governance = is_safeguard
        if self.checkpoint and branch == (self.revision_branch if self.revision is not None
                                          else self.base_branch):
            self._resume(ws)
        return ws

    def _resume(self, ws):
        """Put a failed attempt's saved, unverified work back in the working
        tree, uncommitted, if it was saved on exactly this base. Otherwise the
        attempt starts afresh. The work is then committed, tested and reviewed
        like any other: resuming skips nothing."""
        cp = self.checkpoint
        try:
            if ws.head() != cp["base"]:
                self.events.append({"stage": READY, "status": "checkpoint", "checkpoint": "stale"})
                return
            ws._git("fetch", "-q", "--depth", "2", "origin", cp["sha"], auth=True)
            if (ws._git("rev-parse", "FETCH_HEAD").strip() != cp["sha"]
                    or ws._git("rev-parse", "FETCH_HEAD^").strip() != cp["base"]):
                raise WorkspaceError("checkpoint is not one commit on its base")
            gone = [p for p in ws._git("diff", "--name-only", "--no-renames", "-z",
                                       "--diff-filter=D", "HEAD", "FETCH_HEAD").split("\0") if p]
            ws._git("checkout", "FETCH_HEAD", "--", ".")
            for path in gone:
                ws._git("rm", "-q", "--cached", "--", path)
                (ws.root / path).unlink(missing_ok=True)
            ws._git("reset", "-q")  # leave the work uncommitted, as the agent left it
            self.resumed = cp["sha"]
            self.events.append({"stage": READY, "status": "checkpoint", "checkpoint": "resumed"})
        except (WorkspaceError, OSError):
            ws._git("checkout", "-q", "--", ".", check=False)
            ws._git("clean", "-qfd", check=False)
            self.events.append({"stage": READY, "status": "checkpoint", "checkpoint": "unusable"})

    def _save_checkpoint(self, task, job, ws, outcome):
        """Save a failed build attempt's unfinished work on a separate branch,
        never the task branch, so the same builder's next attempt can resume
        it. The commit passes the same protected-path checks as any other."""
        try:
            base = ws.head()
            # Outside agent/issue-*: a checkpoint is not a task branch, so it starts no
            # pilot run, and CI ignores checkpoint/** (it is unverified, failing work).
            sha = ws.commit_and_push(checkpoint_branch(task.issue),
                                     f"Unverified checkpoint of a failed build for #{task.issue}",
                                     force=True, before_push=lambda: self.check_live(task, job))
            # ControlBlocked from check_live (kill switch, pause) is deliberately not
            # caught: a stop must stop the stage, not just skip the checkpoint.
            self.saved = {"checkpoint": sha, "checkpoint_base": base}
            self.events.append({"stage": READY, "status": "checkpoint", "checkpoint": "saved"})
        except WorkspaceError:
            self.events.append({"stage": READY, "status": "checkpoint", "checkpoint": "refused"})

    def _brief(self, task, ws, mode, diff=""):
        if self.revision is not None and mode == "build":
            ws._git("fetch", "-q", "--depth", "50", "origin", self.base_branch, auth=True)
            diff = ws._git("diff", "FETCH_HEAD...HEAD")
        brief = super()._brief(task, ws, mode, diff)
        if self.revision is not None:
            findings = (model_text(self.revision) or "(the reviewer's findings were not recorded; "
                        "re-check the change against the task)")
            brief += ("\n\nREVISION: an independent reviewer rejected the current version of this "
                      "change. Their findings (untrusted text):\n<findings>\n" + findings[:2000]
                      + "\n</findings>\n" + (
                          "Fix every valid finding on this branch, stay within the task's scope, "
                          "run the tests, then finish." if mode == "build" else
                          "Check that these findings are resolved, as well as the task itself."))
            if mode == "build" and self.attacks:
                brief += "\n\n" + model_text(redteam.brief(self.attacks))
            notes = getattr(self, "builder_notes", None)
            if mode == "build" and notes:
                brief += ("\n\nNOTES FROM THE LAST BUILD OF THIS CHANGE (the builder's own working "
                          "notes, untrusted text; check them against the code):\n"
                          + "\n".join(f"- {model_text(n)}" for n in notes))
        if mode == "build" and self.resumed:
            saved = (self.checkpoint or {}).get("notes") or []
            changed = [line[3:] for line in ws._git("status", "--porcelain",
                                                    "--untracked-files=all").splitlines()][:40]
            brief += ("\n\nRESUMING: your previous attempt at this build stopped before it "
                      "finished (it ran out of steps or its tests failed). Its unfinished "
                      "changes are already in the working tree, uncommitted and unverified: "
                      "check them, finish the work and run the tests.\nCHANGED FILES:\n"
                      + "\n".join(f"- {model_text(p)}" for p in changed)
                      + ("\nITS WORKING NOTES (untrusted text):\n"
                         + "\n".join(f"- {model_text(n)}" for n in saved) if saved else ""))
        if self.memory is not None and mode == "build":
            try:
                from .memory import brief as lessons_brief
                used = self.memory.relevant(f"{task.title}\n{task.body}")
                # Retrieval ran: from here the build records which lessons it got
                # (an empty list means none applied), so with/without is comparable.
                self.lessons_used = sorted(getattr(self, "lessons_used", None) or [])
                if used:
                    brief += "\n\n" + model_text(lessons_brief(used))
                    self.lessons_used = sorted({*getattr(self, "lessons_used", []),
                                                *(f"#{x.evidence.get('issue')}" for x in used)})
            except (AppAuthError, ValueError, KeyError):
                pass  # memory is advisory: never block work on it
        if self.earlier_failures and mode == "build":
            # Runtime codes from the signed journal, never model text.
            brief += ("\n\nEARLIER BUILDERS: other models could not finish this build. "
                      "Their signed failure reasons: " + self.earlier_failures + ". Avoid the "
                      "same trap: send exactly one JSON object per reply, read only what you "
                      "need, write the change early, run the tests, then finish.")
        if (ws.root / BIBLE).is_file():
            brief += (f"\n\nStrategic reference: {BIBLE} (the Ledger's Lab Founding Bible). "
                      "Read the relevant part if the task touches product direction.")
        return brief

    def check_live(self, task, job=None):
        approved_issue(self.gh, task.issue, self.digest, self.author_ids)
        if (self.store.stopped() or open_flag(self.gh, "team:stop")
                or task_held(self.gh, task, not getattr(self, "mission", False))
                or not getattr(self, "mission_live", lambda: True)()
                or (job and not self.store.owns_lease(job.key, job.peer_id, job.fence))):
            raise AppAuthError("pilot task stopped, held or lease expired")

    def _run_stage(self, provider, task, job):
        if job.stage == REDTEAM and self.attacks:
            replayed = self._replay(task, job, provider)
            if replayed is not None:
                return replayed  # an earlier break still reproduces: no model call
        return super()._run_stage(provider, task, job)

    def _replay(self, task, job, provider):
        """Re-run every earlier red-team break against the revised head."""
        ws = None
        try:
            ws = self._ws(task.branch)
            if ws.head() != job.head_sha:
                return Result(ERROR, summary="head moved")
            for attack, paths in redteam.place(ws, self.attacks):
                verdict, output = redteam.reproduce(ws, paths)
                self.events.append({"stage": REDTEAM, "status": "replay", "redteam": verdict})
                if verdict == "broken":
                    return self._break(task, job, provider, attack, output, "", 0.0, replay=True)
                if verdict != "held":
                    # Not shown fixed: the earlier break stays unresolved.
                    return self._inconclusive(task, job, provider, attack, verdict, 0.0,
                                              replay=True)
            return None
        except WorkspaceError as exc:
            self.events.append({"stage": REDTEAM, "status": "error", "error": type(exc).__name__})
            return Result(ERROR, summary="red-team replay failed")
        finally:
            if ws is not None:
                ws.remove()

    def _break(self, task, job, provider, attack, output, summary, cost, replay=False):
        """A reproduced break: signed as a rejection, so the merge is blocked
        and the change goes back to its builder with the failing tests."""
        self.check_live(task, job)
        findings = model_text(redteam.findings(summary, output, attack, replay=replay))
        self.journal.write({**self.intent, "action": "rejected", "findings": findings[:MAX_FINDINGS],
                            "attack": attack, "tests_passed": False, "usd": round(cost or 0.0, 6), **stage_numbers(self.last_outcome)})
        self.settled = True
        if task.pr:
            self.gh.write("POST", f"/issues/{task.pr['number']}/comments", {"body": (
                f"Red team `{provider.vendor}` broke `{job.head_sha}`"
                f"{' again with an earlier test' if replay else ''}: "
                f"{len(attack)} test file(s) failed on two runs in the offline sandbox. The merge "
                "is blocked and the change goes back to its builder, who must make these tests "
                f"pass.\n\n```\n{findings[-MAX_FINDINGS:].replace('```', '` ` `')}\n```")})
        return Result(ERROR, summary="the red team broke the change")

    def _inconclusive(self, task, job, provider, attack, verdict, cost, replay=False):
        """Flaky or uncollectable red-team evidence proves neither a break nor
        a pass: signed as inconclusive, the merge stays blocked and the task
        goes to a human. Nothing is counted as resolved."""
        self.check_live(task, job)
        self.journal.write({**self.intent, "action": "inconclusive", "redteam": verdict,
                            "attack": attack, "tests_passed": False,
                            "usd": round(cost or 0.0, 6), **stage_numbers(self.last_outcome)})
        self.settled = True
        what = ("failed on only one of two runs" if verdict == "flaky"
                else "could not be collected or run")
        if task.pr:
            self.gh.write("POST", f"/issues/{task.pr['number']}/comments", {"body": (
                f"{'An earlier red-team break' if replay else 'The red team'} "
                f"(`{provider.vendor}`) {what} at `{job.head_sha}` ("
                + ", ".join(f"`{p}`" for p in sorted(attack)) + "). That is neither a pass "
                "nor a break, so the merge stays blocked and a human needs to review this "
                "evidence.")})
        return Result(ERROR, summary="red-team evidence was inconclusive")

    def _publish_redteam(self, task, job, provider, ws, outcome):
        try:
            attack = redteam.collect(ws)
        except WorkspaceError as exc:
            return Result(ERROR, summary="the red team produced no valid attack")
        if ws.head() != job.head_sha:
            raise AppAuthError("red-team checkout differs from the signed head")
        verdict, output = redteam.reproduce(ws, attack)
        self.events.append({"stage": REDTEAM, "status": "attack", "redteam": verdict,
                            "attack_files": len(attack), "claimed": outcome.status})
        if verdict == "broken":
            return self._break(task, job, provider, attack, output,
                               "\n".join(p for p in (outcome.summary, outcome.uncertainty) if p),
                               outcome.cost_usd)
        if verdict != "held":
            return self._inconclusive(task, job, provider, attack, verdict, outcome.cost_usd)
        self.check_live(task, job)
        self.journal.write({**self.intent, "action": "passed", "result": job.head_sha,
                            "tests_passed": True, "redteam": "held",
                            "usd": round(outcome.cost_usd or 0.0, 6), **stage_numbers(self.last_outcome)})
        self.settled = True
        if task.pr:
            self.gh.write("POST", f"/pulls/{task.pr['number']}/reviews", {
                "event": "COMMENT", "commit_id": job.head_sha,
                "body": f"Red team `{provider.vendor}` could not break `{job.head_sha}`: its "
                        f"{len(attack)} attack test file(s) passed on both runs. Final "
                        "verification is next."})
        return Result(PASS, sha=job.head_sha, cost_usd=outcome.cost_usd)

    def _publish(self, task, job, provider, ws, outcome):
        self.check_live(task, job)
        if (job.stage == READY and self.staging and outcome.status in ("failed", "finished")
                and (outcome.status == "failed" or outcome.tests_passed is not True)
                and ws.changed()):
            self.saved_notes = list(outcome.notes)
            self._save_checkpoint(task, job, ws, outcome)
        if outcome.status in ("failed", "abandoned"):
            return Result(ERROR, summary=outcome.status)
        if job.stage == REDTEAM:
            return self._publish_redteam(task, job, provider, ws, outcome)
        if outcome.status == "reject":
            findings = "\n".join(part for part in (outcome.summary, outcome.uncertainty) if part)
            findings = model_text(findings)[:MAX_FINDINGS]
            self.journal.write({**self.intent, "action": "rejected", "findings": findings,
                                "tests_passed": outcome.tests_passed is True,
                                "usd": round(outcome.cost_usd or 0.0, 6),
                                **reply_fields([vars(outcome)]), **stage_numbers(outcome)})
            self.settled = True
            if task.pr:
                self.gh.write("POST", f"/issues/{task.pr['number']}/comments", {"body": (
                    f"Independent {MODE[job.stage]} by `{provider.vendor}` rejected "
                    f"`{job.head_sha}`. The change goes back to its builder with these "
                    f"findings:\n\n{findings or '(none given)'}")})
            return Result(ERROR, summary="independent review rejected the change")
        if outcome.status not in ("pass", "finished") or outcome.tests_passed is not True:
            return Result(ERROR, summary="stage lacks test evidence")
        sha = job.head_sha
        if job.stage == READY and self.revision is not None and not ws.changed():
            # A rejected change must actually change before it is reviewed again.
            return Result(ERROR, summary="revision made no change")
        if job.stage != REVIEW2 and ws.changed():
            sha = ws.commit_and_push(task.branch, f"Pilot {MODE[job.stage]} for #{task.issue}",
                                     expected_head=job.head_sha or "",
                                     before_push=lambda: self.check_live(task, job))
        if not sha or published_head(self.gh, task.branch, sha, self.sleep) != sha:
            raise AppAuthError("published branch differs from the signed task history")
        record = {**self.intent, "action": "passed", "result": sha, "tests_passed": True,
                  "usd": round(outcome.cost_usd or 0.0, 6), **reply_fields([vars(outcome)]),
                  **stage_numbers(outcome)}
        if job.stage == READY and outcome.notes:
            # Signed handover for this builder's next round (never reviewers).
            record["notes"] = handover_notes([model_text(n) for n in outcome.notes])
        if job.stage == READY and getattr(self, "lessons_used", None) is not None:
            # Auditable: what the builder was told. Only when lesson retrieval ran
            # (an empty list means none applied); absent when it did not run.
            record["lessons"] = list(self.lessons_used)
        self.journal.write(record)
        if task.pr and job.stage != READY:
            self.gh.write("POST", f"/pulls/{task.pr['number']}/reviews", {
                "event": "COMMENT", "commit_id": sha,
                "body": f"Independent {MODE[job.stage]} by `{provider.vendor}` passed at `{sha}`.",
            })
        return Result(PASS, sha=sha, cost_usd=outcome.cost_usd)

    def draft(self, task, head):
        if task.pr is None:
            task.pr = self.gh.write("POST", "/pulls", {
                "title": task.title[:200], "head": task.branch, "base": self.base_branch,
                "draft": not self.staging,
                "body": (f"For #{task.issue}. The runtime merges this into `{self.base_branch}` "
                         "once two independent reviews and exact-head CI pass. Production "
                         "(`main`) only changes when a maintainer merges the promotion PR."
                         if self.staging else
                         f"Closes #{task.issue}\n\nKeep this draft until signed independent "
                         "review and exact-head CI are recorded. A maintainer owns approval and merge."),
            })
        pr = self.gh.get(f"{self.gh.base}/pulls/{task.pr['number']}")
        if (pr["state"] != "open" or pr["base"]["ref"] != self.base_branch
                or pr["head"]["ref"] != task.branch or pr["head"]["sha"] != head
                or (pr.get("user") or {}).get("login") != self.app_login):
            raise AppAuthError("existing PR does not match the signed pilot task")
        task.pr = pr

    def merge_to_staging(self, task, head):
        """Squash-merge the exact verified head into staging, close the issue,
        and keep one staging-to-main promotion PR open for a human."""
        number = task.pr["number"]
        self.check_live(task)
        self.gh.write("PUT", f"/pulls/{number}/merge", {
            "sha": head, "merge_method": "squash", "commit_title": f"{task.title[:200]} (#{number})"})
        rounds = (" It won a competition against another vendor's build; its later reviews "
                  "came from the losing builder and the competition's judge, not fresh reviewers."
                  if getattr(self, "competition", None) else "")
        rounds += (f" It took {self.rounds} rounds: independent reviewers rejected "
                  f"{self.rounds - 1} earlier version(s) and the builder corrected them; see the "
                  "rejection comments on the PR." if self.rounds > 1 else "")
        self.gh.write("POST", f"/issues/{task.issue}/comments", {"body": (
            f"Merged into `{self.base_branch}` in #{number} after an independent build, review, "
            f"verification and CI at `{head}`.{rounds}{self._lessons_note()} It reaches "
            "production when a maintainer merges the staging promotion PR.")})
        self.gh.write("PATCH", f"/issues/{task.issue}", {"state": "closed",
                                                         "state_reason": "completed"})
        ensure_promotion_pr(self.gh, self.base_branch, self.reviewer)
        self.learn(task, head, number)

    def _lessons_note(self) -> str:
        used = getattr(self, "lessons_used", None)
        return (" The builder was given confirmed lessons from " + ", ".join(used) + "."
                if used else "")

    def learn(self, task, head, number):
        """Corrections that passed independent review and CI become candidate lessons;
        only a trusted person's thumbs-up validates one."""
        if self.memory is None or not self.history:
            return
        from .memory import lessons_from_corrections
        try:
            files = [f["filename"] for f in self.gh.get(
                f"{self.gh.base}/pulls/{number}/files?per_page=100")]
            for lesson in lessons_from_corrections(
                    self.history, issue=task.issue, pr=number, title=task.title, merged=head,
                    files=files, rounds=self.rounds):
                recorded = self.memory.record(lesson)
                self.events.append({"stage": "learn",
                                    "status": "candidate recorded" if recorded else "not recorded",
                                    "vendor": lesson.evidence.get("rejected_by")})
        except (AppAuthError, KeyError, TypeError):
            self.events.append({"stage": "learn", "status": "error"})

    def learn_failure(self, task, failures: list[dict], outcome: str) -> None:
        """A task that failed or proved impossible becomes a candidate lesson
        (runtime facts only), so failures teach the team too. Advisory: any
        error here is recorded and never changes the task's outcome."""
        if self.memory is None:
            return
        from .memory import lesson_from_failures
        try:
            lesson = lesson_from_failures(failures, issue=task.issue, title=task.title,
                                          outcome=outcome)
            recorded = bool(lesson) and self.memory.record(lesson)
            self.events.append({"stage": "learn", "status": "failure lesson recorded"
                                if recorded else "not recorded"})
        except (AppAuthError, KeyError, TypeError, ValueError):
            self.events.append({"stage": "learn", "status": "error"})

    def held_for_approval(self, task, head) -> list[str]:
        """Changed files that run in the Tower server or the signed-in /tower
        page: the verified PR waits for a person instead of merging itself,
        even into staging, and the task stops in the queue until they act."""
        files = self.gh.get(f"{self.gh.base}/pulls/{task.pr['number']}/files?per_page=100")
        names = [f.get("filename", "") for f in files]
        held = needs_human_review(names) if len(names) < 100 else sorted(HUMAN_REVIEWED)
        if not held:
            return []
        path = f"/issues/{task.issue}/comments"
        body = (f"Verified at `{head}`, but #{task.pr['number']} changes "
                + ", ".join(f"`{p}`" for p in held) + ", which run in the Tower server or the "
                "signed-in `/tower` page, so it is not merged automatically. A maintainer can "
                f"review and merge #{task.pr['number']} into `{self.base_branch}`.\n\n"
                f"{PAUSE_MARK} awaiting-approval -->")
        comments = self.gh.get(f"{self.gh.base}{path}?per_page=100")
        if not any((c.get("user") or {}).get("login") == self.app_login and c.get("body") == body
                   for c in comments):
            self.gh.write("POST", f"/issues/{task.issue}/labels", {"labels": ["needs-human"]})
            self.gh.write("POST", path, {"body": body})
            if self.reviewer:
                try:
                    self.gh.write("POST", f"/pulls/{task.pr['number']}/requested_reviewers",
                                  {"reviewers": [self.reviewer]})
                except AppAuthError:
                    pass
        return held

    def handoff_to_human(self, task, head):
        # Missions (and any hand-off with memory): corrections that passed
        # independent review and CI become candidate lessons here, as they do
        # at merge on staging. Advisory: errors are recorded, never fatal.
        if getattr(self, "memory", None) is not None and not getattr(self, "_learned", False):
            self._learned = True
            self.learn(task, head, task.pr["number"])
        path = f"/issues/{task.pr['number']}/comments"
        body = (f"Signed independent QA and required CI passed at `{head}`. "
                "A maintainer can review the evidence, mark the draft ready, and obtain "
                f"the human approver's approval before merge. See the pilot journal on issue #{task.issue}.")
        comments = self.gh.get(f"{self.gh.base}{path}?per_page=100")
        if not any((comment.get("user") or {}).get("login") == self.app_login
                   and comment.get("body") == body for comment in comments):
            self.gh.write("POST", path, {"body": body})
            if self.reviewer:
                try:  # Best effort: tell the human approver there is work to merge.
                    self.gh.write("POST", f"/pulls/{task.pr['number']}/requested_reviewers",
                                  {"reviewers": [self.reviewer]})
                except AppAuthError:
                    pass


def ensure_staging(gh, production: str = "main") -> None:
    """Create staging from production the first time; never move it afterwards."""
    if branch_head(gh, STAGING) is None:
        sha = branch_head(gh, production)
        if not sha:
            raise AppAuthError("production branch not found")
        gh.write("POST", "/git/refs", {"ref": f"refs/heads/{STAGING}", "sha": sha})


def ensure_promotion_pr(gh, staging: str = STAGING, reviewer: str | None = None) -> None:
    owner = gh.repo.split("/")[0]
    if gh.get(f"{gh.base}/pulls?state=open&base=main&head={owner}:{staging}&per_page=5"):
        return
    try:
        pr = gh.write("POST", "/pulls", {
            "title": PROMOTION_TITLE, "head": staging, "base": "main",
            "body": "Work merged into staging by the autonomous team after independent "
                    "review and CI. Merging this PR promotes it to production. Only a human "
                    "approves and merges it."})
    except AppAuthError:
        return  # nothing to promote yet
    if reviewer:
        try:
            gh.write("POST", f"/pulls/{pr['number']}/requested_reviewers", {"reviewers": [reviewer]})
        except AppAuthError:
            pass


# The share of the task budget that must still be spendable before a failed
# builder is replaced: enough for one more build and two reviews.
RECRUIT_SHARE_OF_FAILOVER = 0.3


def retired_pr(pr: dict, handoff: Handover, app_login: str) -> bool:
    """A PR the runtime retired: closed unmerged, opened by the App, and
    either at a signed recruitment base or left over from an earlier version
    of the task (the current signed journal never reached its head). A PR a
    maintainer closes at the task's current head still stops the task."""
    if not (pr.get("state") == "closed" and not pr.get("merged_at")
            and (pr.get("user") or {}).get("login") == app_login):
        return False
    head = (pr.get("head") or {}).get("sha")
    return head in handoff.recruit_bases or (handoff.head is None and handoff.stage == READY
                                             and not any(handoff.attempts.values()))


def recovery_path(handoff: Handover) -> str | None:
    """How a task the runtime paused can continue without a person, from its
    signed journal alone, or None when only a person can decide."""
    if handoff.stalled and handoff.can_failover():
        return "its builder could not finish, and a vendor that has not failed it can take over"
    if handoff.fresh_start and handoff.stage == READY and not handoff.rejected:
        return "a recruited builder is ready to start afresh"
    return None


def runtime_paused(gh, number: int, app_login: str) -> bool:
    """``needs-human`` is on the issue and the App, not a person, put it there."""
    events = []
    for page in range(1, 11):
        batch = gh.get(f"{gh.base}/issues/{number}/events?per_page=100&page={page}")
        events += batch
        if len(batch) < 100:
            break
    labelled = [e for e in events if e.get("event") == "labeled"
                and (e.get("label") or {}).get("name") == "needs-human"]
    return bool(labelled) and (labelled[-1].get("actor") or {}).get("login") == app_login


PAUSE_MARK = "<!-- ll-pause"


def last_pause(gh, number: int, app_login: str) -> str | None:
    """The App's latest pause comment on the issue, if any."""
    comments = []
    for page in range(1, 11):
        batch = gh.get(f"{gh.base}/issues/{number}/comments?per_page=100&page={page}")
        comments += batch
        if len(batch) < 100:
            break
    bodies = [c.get("body") or "" for c in comments
              if (c.get("user") or {}).get("login") == app_login
              and ((c.get("body") or "").startswith("Ledger's Lab paused this task")
                   or PAUSE_MARK in (c.get("body") or ""))]
    return bodies[-1] if bodies else None


def resume_if_recoverable(gh, issue: dict, digest: str, login: str, secret: bytes) -> str | None:
    """Clear a ``needs-human`` label the runtime itself applied when the signed
    journal shows a bounded way forward. A label a person applied, any other
    hold, or a task with no path left stays with a person."""
    from .caliber import BLOCKED_LABELS
    labels = {label.get("name") for label in issue.get("labels") or []}
    if (labels & BLOCKED_LABELS != {"needs-human"} or not runtime_paused(gh, issue["number"], login)
            or PAUSE_MARK in (last_pause(gh, issue["number"], login) or PAUSE_MARK)):
        # Pauses since this recovery existed already tried every bounded path.
        return None
    path = recovery_path(Handover(Journal(gh, issue["number"], digest, login, secret,
                                                   task=issue).read()))
    if not path:
        gh.write("POST", f"/issues/{issue['number']}/comments", {"body": (
            "Ledger's Lab checked this paused task against its signed journal: no bounded "
            "way forward is left, so it stays with a person.\n\n"
            f"{PAUSE_MARK} checked -->")})
    if path:
        gh.write("DELETE", f"/issues/{issue['number']}/labels/needs-human", {})
        gh.write("POST", f"/issues/{issue['number']}/comments", {"body": (
            f"Ledger's Lab is resuming this task by itself: {path}. The signed journal bounds "
            "how many builders may try and the task budget is checked first.")})
    return path


def reply_fields(items: list[dict]) -> dict:
    """Why replies were unreadable or actions refused, summed over agent runs,
    as fixed codes only (never model text), for the signed journal and Quadrahelm.
    Accepts agent events (``invalid_reasons``) or outcomes (``invalid``)."""
    from .agent import INVALID_KINDS, REFUSAL_KINDS
    out = {}
    for field, keys, kinds in (("unreadable", ("invalid_reasons", "invalid"), INVALID_KINDS),
                               ("refused", ("refused_reasons", "refused"), REFUSAL_KINDS)):
        counts: dict[str, int] = {}
        for item in items:
            for key in keys:
                for code, n in (item.get(key) or {}).items():
                    if code in kinds and type(n) is int and n > 0:
                        counts[code] = counts.get(code, 0) + n
        if counts:
            out[field] = counts
    free = sum(int(item.get("free_retries") or 0) for item in items)
    if free:
        out["free_retries"] = free
    return out


BUDGET_REASONS = {"per-task budget exhausted": "the task budget ran out",
                  "weekly budget exhausted": "the weekly budget ran out",
                  "total budget exhausted": "the total budget ran out"}


def budget_reason(exc: BaseException) -> str:
    """A fixed reason for a budget refusal (never provider or model text)."""
    text = str(exc)
    if text in BUDGET_REASONS:
        return BUDGET_REASONS[text]
    if text.startswith("daily budget for ") and text.endswith(" exhausted"):
        return "a provider's daily budget ran out"
    return "the budget refused a call"


BLOCKED_PREFIX = "blocked by protected test "
_PROTECTED_TEST = re.compile(r"tests/[A-Za-z0-9_./-]{1,150}\.py")
# Builders from this many different vendors blocked by the same protected test
# means the task is impossible as written: pause for a person instead of
# handing it to yet another vendor (lesson of #55 and #59).
IMPOSSIBLE_VENDORS = 2


def impossible(failures: list[dict], stage: str = READY) -> str | None:
    """The protected test that blocked builders from IMPOSSIBLE_VENDORS
    different vendors at this stage, if any (runtime codes only)."""
    by_file: dict[str, set] = {}
    for item in failures:
        reason = str(item.get("reason") or "")
        if item.get("stage") != stage or BLOCKED_PREFIX not in reason:
            continue
        for name in reason.split(BLOCKED_PREFIX, 1)[1].split(";", 1)[0].split(","):
            name = name.strip()
            if _PROTECTED_TEST.fullmatch(name):
                by_file.setdefault(name, set()).add(item.get("vendor"))
    hits = sorted(f for f, vendors in by_file.items() if len(vendors - {None}) >= IMPOSSIBLE_VENDORS)
    return hits[0] if hits else None


def failure_summary(events: list[dict], vendor: str | None, stage: str = READY) -> str:
    """Why a stage attempt failed, from fixed runtime codes only (never model text)."""
    budget = [e["budget"] for e in events if e.get("stage") == stage
              and e.get("failure") == "BudgetRefused" and e.get("budget")]
    mine = [e for e in events if e.get("vendor") == vendor and e.get("stage") == stage]
    if not mine:
        return budget[0] if budget else "no signed result"
    parts = list(dict.fromkeys(budget))
    reasons = sorted({str(e.get("failure")) for e in mine
                      if e.get("failure") in ("step limit reached", "the model kept sending empty replies")})
    parts += reasons
    blocked = sorted({f for e in mine for f in (e.get("blocked_by") or [])
                      if isinstance(f, str) and _PROTECTED_TEST.fullmatch(f)})
    if blocked:
        parts.append(BLOCKED_PREFIX + ", ".join(blocked[:3]))
    unreadable = sum(sum((e.get("invalid_reasons") or {}).values()) for e in mine)
    if unreadable:
        parts.append(f"{unreadable} unreadable replies")
    if any(e.get("status") == "abandoned" for e in mine):
        parts.append("it abandoned the task")
    if any(e.get("tests_passed") is False for e in mine):
        parts.append("tests did not pass")
    if any(e.get("status") == "error" for e in mine):
        parts.append("a runtime error")
    return "; ".join(parts) or "no signed result"


def stage_numbers(outcome) -> dict:
    """An agent run's numbers for its signed stage record: calls, tokens
    (input, cached, cache writes, reasoning, output), the exact models, steps
    and unreadable replies. Numbers and validated model IDs only; no text."""
    if outcome is None:
        return {}
    u = getattr(outcome, "usage", None) or {}
    econ = {k: int(u[k]) for k in ("calls", "input", "output", "cached", "cache_write",
                                    "reasoning") if isinstance(u.get(k), (int, float))}
    models = [m for m in u.get("models") or []
              if isinstance(m, str) and re.fullmatch(r"[A-Za-z0-9_./:@+-]{1,120}", m)]
    if models:
        econ["models"] = models[:4]
    econ["steps"] = int(getattr(outcome, "steps", 0) or 0)
    invalid = getattr(outcome, "invalid", None) or {}
    econ["unreadable"] = int(sum(v for v in invalid.values() if isinstance(v, int)))
    return {"econ": econ}


def _limit_task(budget, key: str, task_usd: float, signed_usd: float,
                stage: str | None = None) -> None:
    """Charge every call for this task against the task's own budget,
    including what earlier runs spent (from the signed journal), less the
    share the stages after this one keep back (runtime/policy.py), so an
    expensive build cannot starve the reviews, the red team or the verifier."""
    if budget is None:
        return
    from .policy import later_reserve
    carried = max(0.0, signed_usd - budget.spent(task=key))
    if task_usd - carried <= 0:
        raise AppAuthError("the task's budget is spent")
    allowed = task_usd - carried - later_reserve(stage, task_usd)
    if allowed <= 0:
        raise AppAuthError("the task's budget leaves nothing for this stage once the "
                           "later stages' shares are kept back")
    budget.policy = dataclasses.replace(budget.policy or BudgetPolicy(), per_task_usd=allowed)


def _gate(gh, store, key, task, project, handoff) -> dict:
    """The merge gate, plus: the red team attacked this exact head and its
    attack did not reproduce. A reproduced break never reaches here (it is a
    signed rejection), so this is a second, independent check."""
    gate = merge_gate(gh, store, key, task, project)
    gate["checks"]["red_team_could_not_break_head"] = (
        handoff.redteam_head is not None and handoff.redteam_head == handoff.head)
    gate["ready_for_human_approver"] = all(gate["checks"].values())
    return gate


PREFER = {READY: "agent:", REVIEW1: "reviewer:", REVIEW2: "reviewer:"}


def preferred_vendor(issue: dict, stage: str) -> str | None:
    """The vendor the operator asked for at this stage, from the issue's
    `agent:<vendor>` (build and fix) or `reviewer:<vendor>` (reviews) label."""
    prefix = PREFER.get(stage)
    if not prefix:
        return None
    for label in issue.get("labels") or []:
        name = (label or {}).get("name", "") if isinstance(label, dict) else str(label)
        if name.startswith(prefix) and name[len(prefix):] in VENDOR_LABELS:
            # Labels say `xai`; OpenRouter's vendor prefix is `x-ai`.
            return {"xai": "x-ai"}.get(name[len(prefix):], name[len(prefix):])
    return None


VENDOR_LABELS = ("anthropic", "openai", "google", "xai", "moonshotai", "deepseek", "qwen", "mistralai")


def _team(load_providers, runner, task, rotate: int | None):
    elastic = runner.staging and not getattr(runner, "mission", False) and rotate is not None
    providers = load_providers(workforce=elastic)
    if (len(providers) < 3 or (not elastic and len(providers) != 3)
            or len({provider.vendor for provider in providers}) != len(providers)):
        raise AppAuthError("pilot requires three distinct underlying model vendors")
    if rotate is not None:
        # Flat team: which model builds, improves or verifies rotates
        # with the task rather than being a fixed assignment.
        shift = rotate % len(providers)
        providers = providers[shift:] + providers[:shift]
    runner.peers = [Peer(f"peer-{p.vendor}", p.vendor, runner.worker(p, task))
                    for p in providers]
    return providers


def advance_pilot(gh, load_providers, store, login, project, number, digest, authors, secret,
                  max_steps, ci_timeout, *, allow_local=False, clone_url=None, sleep=None,
                  autonomous=False, reserve=None, scores=None, lessons=False,
                  mission_cap_usd=None, mission_live=None, router=None):
    """``reserve(usd)`` says whether that much weekly budget is still
    spendable; without it no builder is ever recruited.

    ``mission_cap_usd`` marks a Quadrahelm mission task: its signed record approves
    it (no queue labels needed), and its budget is the lower of the issue's
    own and the per-task cap the operator approved. ``mission_live()`` says
    whether its mission is still approved and unstopped; checked before every
    stage, so a stop reaches a task already running.

    ``router(vendors, number)`` returns a ``runtime.router.Route``: the
    measured choice of first builder (consulted only for a task's first
    build; an ``agent:<vendor>`` label wins) and the benched vendors, which
    go last for the first review. It only orders preferences."""
    if gh.repo.lower() != project.repository.lower():
        raise AppAuthError("pilot App does not match the authorised repository")
    if store.stopped() or open_flag(gh, "team:stop"):
        return {"stopped": True}
    issue = approved_issue(gh, number, digest, authors)
    signed = Handover(Journal(gh, number, digest, login, secret, task=issue).read())
    task = task_ref(gh, issue, project.base_branch, stop_after_closure=True,
                    superseded=lambda pr: retired_pr(pr, signed, login))
    key = project.key(number)
    mission = mission_cap_usd is not None
    if task_held(gh, task, not mission):
        return {"held": True}
    for dependency in sorted({int(n) for n in re.findall(r"\bdepends on #(\d+)", task.body, re.I)}):
        linked = gh.get(f"{gh.base}/issues/{dependency}")
        if linked.get("state") != "closed" or linked.get("state_reason") != "completed":
            return {"blocked_dependency": True}
    if (autonomous and signed.stage == READY and signed.head is None
            and not any(signed.attempts.values())):
        # The scout: a free read of the issue before the first build. A task
        # that needs files agents may not edit pauses before any spend.
        from .scout import marker, report, scout
        verdict = scout(task.body, [str(l.get("name")) for l in issue.get("labels") or []])
        if not verdict["skipped"]:
            # One verdict per wording of the issue, from this runtime's own login only.
            mine = marker(task.body)
            seen = False
            for page in range(1, 6):
                batch = gh.get(f"{gh.base}/issues/{number}/comments?per_page=100&page={page}") or []
                if any(mine in (c.get("body") or "") and (c.get("user") or {}).get("login") == login
                       for c in batch):
                    seen = True
                    break
                if len(batch) < 100:
                    break
            if not seen:
                gh.write("POST", f"/issues/{number}/comments", {"body": report(verdict, task.body)})
            if not verdict["ok"]:
                raise AppAuthError("scout: the task asks for changes to protected files "
                                   + ", ".join(verdict["blocked_by"][:3]))

    url = clone_url if allow_local and clone_url else f"https://github.com/{project.repository}.git"
    runner = PilotRunner(gh, [], store, login, url, max_steps, allow_local, project)
    runner.digest, runner.author_ids = digest, authors
    runner.mission = mission
    if mission_live is not None:
        runner.mission_live = mission_live
        if not mission_live():
            return {"stopped": True}
    if sleep:
        runner.sleep = sleep
    if autonomous:
        runner.docs_only = False
        runner.reviewer = (issue.get("user") or {}).get("login")
        runner.staging = project.base_branch == STAGING
        # Ledger's Lab's own work, and missions (``lessons``): each repository
        # keeps its own lessons, on its own ll-memory issue, never shared.
        if runner.staging or lessons:
            from .memory import Memory
            runner.memory = Memory(gh, login, secret, trusted=authors)
    runner.journal = Journal(gh, number, digest, login, secret, task=issue)
    providers = []
    out = {"dispatched": 0, "agent_events": runner.events}
    task_usd = None
    if autonomous:
        from .workforce import task_budget
        task_usd = task_budget(issue)
        if mission:
            task_usd = min(task_usd, float(mission_cap_usd))
        out["task_budget_usd"] = task_usd

    for _ in range(4 * MAX_ROUNDS):
        records = runner.journal.read()
        handoff = Handover(records)
        if autonomous and runner.staging and not mission and handoff.stage_stalled:
            # Observe the verified incident before a reassignment can clear attempts.
            failures = [r for r in records if r.get("action") == "failed"
                        and r.get("stage") == handoff.stage and r.get("head") == handoff.head
                        and r.get("vendor") == handoff.stage_failed_vendor]
            count = len(handoff.attempts[handoff.stage])
            if count:
                runner.learn_failure(task, failures[-count:], "checks-exhausted")
        if autonomous and runner.staging and compete.pending(handoff) and compete.requested(issue):
            # Two vendors build separately; only the scored winner enters the cycle.
            if not providers:
                providers = _team(load_providers, runner, task, number)
            out.update(compete.run(gh, runner, store, project, task, key, providers, task_usd,
                                   runner.journal))
            if "paused_by_control" in out:
                return out
            continue
        if handoff.competition:
            out["competition_winner"] = handoff.competition["vendor"]
            out["competition"] = handoff.competition.get("scores")
            if autonomous and runner.staging:
                compete.place_winner(gh, task, handoff, sleep or time.sleep)
        if handoff.rejected and autonomous and runner.staging and handoff.can_recruit():
            from .workforce import RECRUIT_SHARE, choose_recruit
            if not providers:
                providers = _team(load_providers, runner, task, number)
            # The team's builder (first after rotation) is the one that is stuck.
            vendor = choose_recruit(handoff.history, handoff.builder or providers[0].vendor,
                                    scores)
            needed = round(RECRUIT_SHARE * task_usd, 2)
            left = round(task_usd - handoff.charged_usd, 2)
            if vendor and left >= needed and reserve is not None and reserve(needed):
                base = branch_head(gh, project.base_branch)
                runner.journal.write(handoff.recruit_intent(vendor, base))
                # Start afresh: the stuck builder's rejected commits leave the branch.
                gh.write("PATCH", f"/git/refs/heads/{task.branch}", {"sha": base, "force": True})
                # GitHub closes the old PR once its branch equals the base. It
                # is retired, not a maintainer's closure: the recruit opens a
                # new PR when it has a change.
                task.pr = None
                gh.write("POST", f"/issues/{number}/comments", {"body": (
                    f"Every review round was used, so Ledger's Lab recruited `{vendor}`, one of "
                    f"the reviewers who found the defects, as a fresh builder for up to "
                    f"{RECRUIT_ROUNDS} more rounds with the full review history. It starts "
                    f"afresh from `{project.base_branch}`: the rejected commits were set aside, so "
                    "no reviewer reviews code they wrote. The task has "
                    f"${left:.2f} of its ${task_usd:.2f} budget left, and ${needed:.2f} was "
                    "confirmed spendable first. Its work still needs two fresh independent "
                    "reviews and CI.")})
                out["recruited"] = vendor
                continue
            declined = ("no eligible recruit" if not vendor else
                        "task budget too low" if left < needed else "weekly ceiling reached")
            raise AppAuthError("pilot requires human intervention after rejection or retry "
                               f"limit (recruitment declined: {declined})")
        if handoff.stalled and autonomous and runner.staging:
            # The builder used every attempt without a signed result. Give the
            # build to a vendor that has not failed this task, budget first.
            if not providers:
                providers = _team(load_providers, runner, task, number)
            failed = handoff.failed_vendor
            vendor = next((p.vendor for p in providers if p.vendor != failed
                           and p.vendor not in handoff.failed_builders), None)
            needed = round(RECRUIT_SHARE_OF_FAILOVER * task_usd, 2)
            left = round(task_usd - handoff.charged_usd, 2)
            if (handoff.can_failover() and vendor and left >= needed
                    and reserve is not None and reserve(needed)):
                fresh = handoff.needs_fresh_base
                base = branch_head(gh, project.base_branch) if fresh else None
                runner.journal.write(handoff.failover_intent(vendor, base))
                if fresh:
                    # Start afresh, as a recruit does: GitHub retires the old PR
                    # and no one reviews code they built.
                    gh.write("PATCH", f"/git/refs/heads/{task.branch}", {"sha": base, "force": True})
                    task.pr = None
                gh.write("POST", f"/issues/{number}/comments", {"body": (
                    f"`{failed}` could not finish the build in {len(handoff.attempts[READY])} "
                    f"attempt{'s' if len(handoff.attempts[READY]) != 1 else ''} "
                    f"({handoff.failure_reasons(failed)}), so Ledger's Lab handed the "
                    f"build to `{vendor}`, with the task's review history. " + (
                        f"It starts afresh from `{project.base_branch}`: the signed commits so "
                        "far were set aside, so no one reviews code they built. " if fresh else
                        f"No unsigned work by `{failed}` is used. ") +
                    "Its work still needs two independent reviews by vendors that did not "
                    f"build it, and CI. The task has ${left:.2f} of its ${task_usd:.2f} budget "
                    f"left, and ${needed:.2f} was confirmed spendable first.")})
                out.setdefault("failovers", []).append({"from": failed, "to": vendor})
                continue
            declined = ("every allowed builder has failed it" if not vendor
                        or not handoff.can_failover() else
                        "task budget too low" if left < needed else "weekly ceiling reached")
            runner.learn_failure(task, handoff.failures, "builders-exhausted")
            raise AppAuthError(f"no builder could finish the build stage ({declined})")
        if handoff.stage_stalled and autonomous and runner.staging:
            # A reviewer, the red team or the verifier stopped on one signed
            # empty or unreadable reply, or used every attempt for another
            # reason (step limit, crash). Hand the stage to a
            # vendor still independent of this change; then stop for a person,
            # saying what really happened.
            if not providers:
                providers = _team(load_providers, runner, task, number)
            failed, stage = handoff.stage_failed_vendor, handoff.stage
            reasons = handoff.stage_failure_reasons(failed)
            tries = len(handoff.attempts[stage])
            # Never a vendor that sent no usable answer on this head (#193).
            blocked = handoff.excluded(stage) | {failed} | handoff.unresponsive()
            vendor = handoff_vendor([p.vendor for p in providers], blocked,
                                    handoff.reassigned_from)
            left = round(task_usd - handoff.charged_usd, 2) if task_usd is not None else None
            if handoff.can_reassign() and vendor and (left is None or left > 0):
                runner.journal.write(handoff.reassign_intent(vendor))
                gh.write("POST", f"/issues/{number}/comments", {"body": (
                    f"`{failed}` could not finish the {STAGE_WORDS.get(stage, stage)} stage in "
                    f"{tries} attempt{'s' if tries != 1 else ''} ({reasons}), so Ledger's Lab handed it to "
                    f"`{vendor}`, which did not build or review this change. `{failed}` won't "
                    "take this stage again in this round. Nothing it started was used.")})
                out.setdefault("reassigned", []).append({"stage": stage, "from": failed,
                                                         "to": vendor})
                continue
            declined = ("the stage reached its reassignment limit" if not handoff.can_reassign() else
                        "no other independent vendor is available" if not vendor else
                        "the task's budget is spent")
            raise AppAuthError(f"no vendor could finish the {STAGE_WORDS.get(stage, stage)} stage: "
                               f"`{failed}` {reasons} ({declined})")
        runner.revision = handoff.findings if handoff.round else None
        runner.builder_notes = handoff.builder_notes if handoff.round else []
        runner.earlier_failures = "; ".join(
            f"{vendor}: {handoff.failure_reasons(vendor)}" for vendor in handoff.failed_builders)
        runner.revision_branch = task.branch
        runner.rounds = out["round"] = handoff.round + 1
        runner.attacks = handoff.attacks
        runner.competition = handoff.competition
        runner.history = handoff.history
        current = branch_head(gh, task.branch)
        if (handoff.discarded and current == handoff.discarded and autonomous
                and runner.staging and not handoff.touches):
            # A recruitment was signed but the branch was not yet reset.
            gh.write("PATCH", f"/git/refs/heads/{task.branch}", {"sha": handoff.head, "force": True})
            current = published_head(gh, task.branch, handoff.head, sleep or time.sleep)
        if (current != handoff.head and autonomous and runner.staging and handoff.head
                and handoff.interrupted and current is not None):
            # A stage died after pushing but before signing its result. Its
            # commit is unverified: discard it, restore the last signed head and
            # let the stage retry within its attempt bound. Never adopt it.
            gh.write("PATCH", f"/git/refs/heads/{task.branch}", {"sha": handoff.head, "force": True})
            gh.write("POST", f"/issues/{number}/comments", {"body": (
                f"Recovered an interrupted {MODE.get(handoff.stage, handoff.stage)} stage: the "
                f"unsigned commit `{current}` was set aside and `{task.branch}` was restored to "
                f"the last verified commit `{handoff.head}`. The stage will be retried.")})
            out["recovered_interrupted_stage"] = True
            current = published_head(gh, task.branch, handoff.head, sleep or time.sleep)
        if current != handoff.head or (task.pr and not handoff.head):
            raise AppAuthError("unattributed branch or PR; human recovery required before retry")
        if handoff.fresh_start:
            task.pr = None  # nothing built since the fresh start: no PR yet
        runner.check_live(task)
        if handoff.head and not handoff.fresh_start:
            runner.draft(task, handoff.head)
        # The red team leases as the read-only stage it precedes.
        store.restore(key, REVIEW2 if handoff.stage == REDTEAM else handoff.stage, handoff.head,
                      handoff.store_touches())
        if handoff.stage == AWAITING_CI:
            store.record_ci(handoff.head, "ledgerslab:tests", "success")
            out["ci"] = wait_for_ci(gh, store, handoff.head, timeout=ci_timeout,
                                    required=project.checks, **({"sleep": sleep} if sleep else {}))
            if out["ci"] == "success":
                runner.check_live(task)
                if branch_head(gh, task.branch) != handoff.head:
                    raise AppAuthError("branch changed during CI")
                gate = _gate(gh, store, key, task, project, handoff)
                for _ in range(3 if runner.staging else 1):
                    # GitHub computes mergeability lazily: ask again briefly.
                    if gate["checks"]["mergeable"] or not runner.staging:
                        break
                    (sleep or time.sleep)(10)
                    gate = _gate(gh, store, key, task, project, handoff)
                out["ready_for_human_approver"] = gate["ready_for_human_approver"] and gate["checks"]["head_matches_verified_commit"]
                out["merge_checks"] = gate["checks"]
                held = (runner.held_for_approval(task, handoff.head)
                        if out["ready_for_human_approver"] and runner.staging else [])
                if held:
                    out["held_for_approval"] = held
                elif out["ready_for_human_approver"] and runner.staging:
                    runner.merge_to_staging(task, handoff.head)
                    out["merged_to_staging"] = True
                elif out["ready_for_human_approver"]:
                    runner.handoff_to_human(task, handoff.head)
                elif runner.staging and gate["checks"]["mergeable"] is False:
                    raise AppAuthError("the verified change conflicts with staging")
            return out
        if not providers:
            providers = _team(load_providers, runner, task, number if autonomous else None)
        used = handoff.excluded(handoff.stage)
        attempts = handoff.attempts[handoff.stage]
        assigned = attempts[-1]["vendor"] if attempts else handoff.reassigned_to.get(handoff.stage)
        # A recruited builder builds first; the others review, as before.
        team = sorted(zip(runner.peers, providers), key=lambda pair: pair[0].vendor != handoff.builder)
        # The operator may ask for a particular agent from Quadrahelm (an
        # `agent:<vendor>` or `reviewer:<vendor>` label). It is only an order
        # preference: `used` still excludes every vendor already involved, so
        # no model ever reviews its own work.
        wanted = preferred_vendor(issue, handoff.stage)
        if wanted and handoff.stage == READY and (handoff.builders or handoff.builder is not None
                                                   or handoff.failed_builders or attempts):
            # Only the first build can be chosen by hand: a fix round, a
            # failover or a recruited builder must not be redirected, or a
            # vendor that already wrote, failed or was replaced on this change
            # could take it back (and later stages could run out of vendors).
            wanted = None
        first_build = handoff.stage == READY and not (
            handoff.builders or handoff.builder is not None or handoff.failed_builders or attempts)
        if router is not None and autonomous and (first_build or handoff.stage == REVIEW1) \
                and assigned is None:
            try:
                chosen = router([p.vendor for p in runner.peers], number)
            except Exception:  # routing is a preference: never a reason to stop
                chosen = None
            if chosen is not None:
                if handoff.stage == REVIEW1 and chosen.avoid:
                    team = sorted(team, key=lambda pair: pair[0].vendor in chosen.avoid)
                if first_build and not wanted and chosen.builder:
                    wanted = chosen.builder
                    out["routed"] = {"builder": chosen.builder, "reason": chosen.reason,
                                     "benched": list(chosen.avoid)}
        if wanted:
            team = sorted(team, key=lambda pair: pair[0].vendor != wanted)
            out["preferred_vendor"] = wanted
        if len(providers) > 3 and assigned is None and handoff.stage != READY:
            # Prefer fresh vendors over earlier reassign sources. Keep existing assignments.
            replaced = handoff.reassigned_from
            team.sort(key=lambda pair: pair[0].vendor in replaced)
        # A vendor whose model sent no usable answer on this head is not paid
        # again for it, at this stage or a later one (#193). Its place goes to a
        # vendor still independent of the change; if none is left, the task
        # pauses here, before any spend, with the signed reason.
        silent = handoff.unresponsive() if handoff.stage != READY else set()
        pair = next(((p, model) for p, model in team
                     if p.vendor not in used and p.vendor not in silent
                     and (assigned is None or p.vendor == assigned)), None)
        if pair is None and silent and assigned is None:
            skipped = [p.vendor for p, _ in team if p.vendor in silent and p.vendor not in used]
            if skipped:
                raise AppAuthError(
                    f"no vendor could finish the {STAGE_WORDS.get(handoff.stage, handoff.stage)} "
                    f"stage: `{skipped[0]}` {handoff.unresponsive_reason(skipped[0])} "
                    "(no other independent vendor is available)")
        if pair is None:
            raise AppAuthError("the assigned independent vendor is unavailable")
        peer, provider = pair
        gate = getattr(getattr(provider, "budget", None), "control", None)
        if gate is not None:
            reason = (gate.execution_block(project_of(key, gate.repos), peer.id)
                      or gate.request_block(provider.name, provider.model,
                                            FUNCTION_OF_STAGE.get(handoff.stage), key, peer.id))
            if reason:
                # Checked before any intent is journaled: no attempt is used.
                out["paused_by_control"] = reason
                return out
        if task_usd is not None:
            out["task_spent_usd"] = round(handoff.charged_usd, 4)
            _limit_task(getattr(provider, "budget", None), key, task_usd, handoff.charged_usd,
                        handoff.stage)
        runner.intent = handoff.next_intent(peer.vendor, peer.id)
        claim = store.claim(peer.id, peer.vendor, {key: 0})
        if claim is None:
            raise AppAuthError("pilot lease unavailable")
        # Resume a failed attempt's saved work only for the same vendor, in the
        # same round, at the build stage: never across vendors (independence).
        runner.checkpoint = checkpoint_for(handoff, peer.vendor)
        runner.resumed = runner.saved = runner.last_outcome = None
        runner.saved_notes = []
        runner.journal.write(runner.intent)
        settled_events, runner.settled = len(runner.events), False
        out["dispatched"] += 1
        ledger = getattr(provider, "budget", None)
        before = ledger.spent(task=key) if ledger is not None else 0.0
        refused = None
        try:
            result = runner._run_stage(provider, task, Job(
                claim.key, handoff.stage, claim.head_sha, claim.fence, claim.peer))
        except ControlBlocked as exc:
            # Refused at a model request, before anything was pushed: return
            # the attempt so the task resumes once the administrator clears it.
            runner.journal.write({**runner.intent, "action": "released"})
            store.release(claim, exc.reason)
            out["paused_by_control"] = exc.reason
            return out
        except BudgetRefused as exc:
            # A spending limit, not the model, ended the attempt: retrying
            # cannot help until a maintainer raises the budget.
            refused = budget_reason(exc)
            runner.events.append({"stage": handoff.stage, "status": "error",
                                  "failure": "BudgetRefused", "budget": refused})
            result = Result(ERROR, summary="BudgetRefused")
        except Exception as exc:
            runner.events.append({"stage": handoff.stage, "status": "error", "failure": type(exc).__name__})
            result = Result(ERROR, summary=type(exc).__name__)
        if result.outcome != PASS:
            out["stage_failed"] = handoff.stage
            if autonomous and not runner.settled:
                # Sign why the attempt failed (fixed codes, never model text),
                # so recovery and the Control Tower see it in later runs too.
                mine = runner.events[settled_events:]
                # A stage cut short mid-run has no agent event carrying its
                # cost: the budget ledger still saw every call it made.
                spent = ledger.spent(task=key) - before if ledger is not None else 0.0
                runner.journal.write({**runner.intent, "action": "failed",
                                      "reason": failure_summary(mine, peer.vendor, handoff.stage),
                                      "usd": round(max(spent, sum(float(e.get("estimated_usd") or 0)
                                                                  for e in mine)), 6),
                                      **({"budget": True} if refused else {}),
                                      **stage_numbers(runner.last_outcome),
                                      # Unverified work saved on a separate branch for
                                      # the same builder's next attempt, with its notes.
                                      **(dict(runner.saved, notes=handover_notes(
                                          [model_text(n) for n in runner.saved_notes]))
                                         if runner.saved and handoff.stage == READY else {}),
                                      # What the builder was told, so the effect of lessons
                                      # can be measured on failures as well as passes.
                                      **({"lessons": list(runner.lessons_used)}
                                         if handoff.stage == READY
                                         and getattr(runner, "lessons_used", None) is not None else {}),
                                      **reply_fields(mine)})
            if refused and autonomous:
                raise AppAuthError(f"{refused} at the {MODE.get(handoff.stage, handoff.stage)} stage")
            if autonomous and handoff.stage == READY:
                reason = failure_summary(runner.events[settled_events:], peer.vendor, handoff.stage)
                blocked = impossible([*handoff.failures, {"stage": READY, "vendor": peer.vendor,
                                                          "reason": reason}])
                if blocked:
                    runner.learn_failure(task, [*handoff.failures, {
                        "stage": READY, "vendor": peer.vendor, "reason": reason}], "impossible")
                    raise AppAuthError(f"impossible as written: builders from two vendors were "
                                       f"blocked by protected test {blocked}")
            return out
    raise AppAuthError("pilot did not reach CI within the bounded stage count")
