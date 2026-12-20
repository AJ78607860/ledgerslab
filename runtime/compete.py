"""Competing implementations for tasks labelled ``compete``.

Two vendors build the task separately, each from the integration branch on its
own branch, without seeing the other's work. The third vendor judges each
entrant blind and read-only (the usual verify stage). The runtime scores both
entrants on tests, diff size and the judge's findings, signs the scores in the
task's journal, posts them on the issue, and puts only the winner on the task
branch. From there the winner goes through the normal cycle unchanged: two
independent reviews, exact-head CI, merge into ``staging``, and production
only through a human. The losing entrant is never opened as a pull request
and is never merged.

Spending: everything the competition costs (both builds, both judgings and
any failed attempt) is charged to the task's own budget, and the competition
may use at most ``COMPETE_SHARE`` of it, so the winner still has budget for
its review rounds. Every stop, hold, kill switch and administrator control
applies to each entrant's stages exactly as to the normal cycle.

Scoring (100 points; deterministic, recorded with every input):

* tests, 40: the builder's run and the judge's own run in the offline
  container both passed. Otherwise the entrant is disqualified.
* review, 40: the judge passed it; a rejection scores 30 less 10 per finding
  (at least 0).
* diff size, 20: the smallest qualifying diff scores 20, a larger one
  20 x smallest / its size. An empty diff is disqualified.

The higher total wins; ties go to the smaller diff, then to fewer findings,
then to the first entrant. With no qualifying entrant a human decides.
"""
from __future__ import annotations

import dataclasses
import re
import time

from .control import FUNCTION_OF_STAGE, ControlBlocked, project_of
from .dispatcher import Job
from .github_app import AppAuthError
from .handover import MAX_ATTEMPTS, SHA, Journal, _usd
from .store import PASS, READY, REVIEW2

COMPETE_LABEL = "compete"
COMPETE_SHARE = 0.6   # the competition may use at most this share of the task budget
LANES = ("a", "b")
JUDGE = REVIEW2       # read-only verification of each entrant's exact head
POINTS = {"tests": 40, "review": 40, "diff": 20}
FINDING = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+\S", re.M)


def requested(issue: dict) -> bool:
    return any(isinstance(label, dict) and label.get("name") == COMPETE_LABEL
               for label in issue.get("labels") or [])


def pending(handoff) -> bool:
    """True while the task's main journal is empty: a competition can only
    decide who builds, never replace work already in the cycle."""
    return (handoff.competition is None and handoff.head is None and not handoff.round
            and not handoff.recruits and not handoff.rejected
            and not handoff.failovers and not handoff.failures
            and not any(handoff.attempts.values()))


def lane_branch(number: int, vendor: str, attempt: int) -> str:
    """Each attempt pushes to a new branch, so an unsigned push from a dead
    attempt is never built on or adopted."""
    return f"agent/issue-{number}-compete-{re.sub(r'[^a-z0-9]+', '-', vendor.lower())}-{attempt}"


def count_findings(text: str) -> int:
    text = (text or "").strip()
    return len(FINDING.findall(text)) or (1 if text else 0)


class Entrant:
    """Replay one entrant's signed lane: a build, then a blind judgement."""

    def __init__(self, records: list[dict]):
        self.builds: list[dict] = []
        self.judgings: list[dict] = []
        self.head = self.vendor = self.peer = self.branch = None
        self.verdict: str | None = None  # passed or rejected, by the judge
        self.findings = ""
        self.judge_vendor = None
        self.judge_tests = False
        self.withdrawn = False  # the builder itself gave up
        self.spent_usd = 0.0
        self._starts = self._settled = 0
        for event in records:
            stage, action = event.get("stage"), event.get("action")
            attempts = self.builds if stage == READY else self.judgings if stage == JUDGE else None
            if attempts is None or self.verdict or self.withdrawn or (
                    stage == READY and self.head) or (stage == JUDGE and not self.head):
                raise AppAuthError("competition journal contains an unexpected stage")
            if action == "start":
                if (len(attempts) >= MAX_ATTEMPTS or event.get("attempt") != len(attempts) + 1
                        or not event.get("vendor") or not event.get("peer")
                        or (attempts and event["vendor"] != attempts[-1]["vendor"])
                        or event.get("head") != (self.head if stage == JUDGE else None)
                        or (stage == JUDGE and event["vendor"] == self.vendor)
                        or (stage == READY and event.get("branch") is None)):
                    raise AppAuthError("competition journal violates entrant independence")
                attempts.append(event)
                self._starts += 1
                continue
            if not attempts or any(attempts[-1].get(k) != event.get(k)
                                   for k in ("attempt", "vendor", "peer", "head")):
                raise AppAuthError("competition result has no matching intent")
            if action == "released":
                attempts.pop()
                self._starts -= 1
                continue
            if action not in ("passed", "rejected"):
                raise AppAuthError("competition journal contains an unexpected event")
            self.spent_usd += _usd(event)
            self._settled += 1
            if stage == READY:
                if action == "rejected":
                    self.withdrawn = True
                    continue
                if not SHA.fullmatch(event.get("result") or "") or event.get("tests_passed") is not True:
                    raise AppAuthError("competition build lacks test evidence")
                self.head, self.vendor, self.peer = event["result"], event["vendor"], event["peer"]
                self.branch = attempts[-1]["branch"]
            else:
                if action == "passed" and (event.get("result") != self.head
                                           or event.get("tests_passed") is not True):
                    raise AppAuthError("competition judgement lacks exact-head test evidence")
                self.verdict, self.judge_vendor = action, event["vendor"]
                self.judge_tests = event.get("tests_passed") is True
                self.findings = str(event.get("findings") or "") if action == "rejected" else ""

    @property
    def charged_usd(self) -> float:
        """Signed costs plus an estimate for every attempt that ended unsigned."""
        from .handover import UNSETTLED_STAGE_USD
        unsettled = max(0, self._starts - self._settled)
        average = self.spent_usd / self._settled if self._settled else UNSETTLED_STAGE_USD
        return self.spent_usd + unsettled * max(average, UNSETTLED_STAGE_USD)

    @property
    def state(self) -> str:
        if self.withdrawn or (not self.head and len(self.builds) >= MAX_ATTEMPTS):
            return "forfeit"
        if not self.head:
            return "build"
        if self.verdict:
            return "judged"
        if len(self.judgings) >= MAX_ATTEMPTS:
            return "unjudged"
        return "judge"


def score(entrants: list[dict]) -> list[dict]:
    """Score entrants (``tests_passed``, ``lines``, ``verdict``, ``findings``)
    and rank them. Returns each with its points and ``winner`` set on one."""
    scored = []
    for e in entrants:
        e = dict(e)
        reasons = []
        if e.get("forfeit"):
            reasons.append(e["forfeit"])
        elif not e.get("tests_passed"):
            reasons.append("tests did not pass")
        elif not e.get("lines"):
            reasons.append("no change")
        e["qualified"] = not reasons
        e["disqualified"] = "; ".join(reasons) or None
        scored.append(e)
    qualified = [e for e in scored if e["qualified"]]
    smallest = min((e["lines"] for e in qualified), default=0)
    for e in scored:
        if not e["qualified"]:
            e["points"] = {"tests": 0, "review": 0, "diff": 0}
        else:
            review = (POINTS["review"] if e.get("verdict") == "passed"
                      else max(0, POINTS["review"] - 10 - 10 * e.get("findings", 0)))
            e["points"] = {"tests": POINTS["tests"], "review": review,
                           "diff": round(POINTS["diff"] * smallest / e["lines"], 2)}
        e["total"] = round(sum(e["points"].values()), 2)
        e["winner"] = False
    if qualified:
        best = min(qualified, key=lambda e: (-e["total"], e["lines"], e.get("findings", 0),
                                             scored.index(e)))
        best["winner"] = True
    return scored


def _record(entrant: Entrant, lane: str, lines: int | None, files: int | None,
            forfeit: str | None = None) -> dict:
    return {"lane": lane, "vendor": entrant.vendor or (entrant.builds[-1]["vendor"]
                                                       if entrant.builds else None),
            "sha": entrant.head, "forfeit": forfeit,
            "tests_passed": bool(entrant.head) and entrant.judge_tests,
            "lines": lines, "files": files, "verdict": entrant.verdict,
            "judge": entrant.judge_vendor, "findings": count_findings(entrant.findings),
            "usd": round(entrant.charged_usd, 4)}


def diff_size(gh, base: str, head: str) -> tuple[int, int]:
    """Lines added plus removed, and files changed, by ``head`` since it left
    ``base`` (three-dot compare, so later base changes are not counted)."""
    data = gh.get(f"{gh.base}/compare/{base}...{head}")
    files = data.get("files") or []
    return sum(int(f.get("additions", 0)) + int(f.get("deletions", 0)) for f in files), len(files)


def table(scored: list[dict]) -> str:
    rows = ["| Entrant | Commit | Tests | Review | Diff (lines, files) | Points | Cost |",
            "| --- | --- | --- | --- | --- | --- | --- |"]
    for e in scored:
        mark = " (winner)" if e["winner"] else ""
        if e["disqualified"]:
            points = f"disqualified: {e['disqualified']}"
        else:
            p = e["points"]
            points = f"**{e['total']}** = {p['tests']} + {p['review']} + {p['diff']}"
        review = (f"{e['verdict']} by `{e['judge']}`"
                  + (f", {e['findings']} finding(s)" if e["verdict"] == "rejected" else "")
                  if e.get("verdict") else "not judged")
        sha = f"`{e['sha'][:12]}`" if e.get("sha") else "none"
        diff = f"{e['lines']}, {e['files']}" if e.get("lines") is not None else "n/a"
        rows.append(f"| `{e['vendor']}`{mark} | {sha} | {'pass' if e['tests_passed'] else 'fail'} "
                    f"| {review} | {diff} | {points} | ${e['usd']:.2f} |")
    return "\n".join(rows)


def place_winner(gh, task, handoff, sleep=time.sleep) -> None:
    """Put the signed winner on the task branch. Idempotent: a run that died
    after signing the result creates the branch on the next pass."""
    from .live_pilot import branch_head, published_head
    if not handoff.competition or handoff.round or len(handoff.touches) != 1:
        return
    if branch_head(gh, task.branch) is None:
        gh.write("POST", "/git/refs", {"ref": f"refs/heads/{task.branch}",
                                       "sha": handoff.competition["result"]})
        published_head(gh, task.branch, handoff.competition["result"], sleep)


def run(gh, runner, store, project, task, key: str, providers: list, task_usd: float,
        journal) -> dict:
    """Advance the competition to a signed decision. Returns a report; a
    control pause returns early and the next pass resumes from the journal."""
    from .live_pilot import _limit_task
    number = task.issue
    builders, judge = providers[:2], providers[2]
    peers = {p.vendor: p for p in runner.peers}
    lanes = {lane: Journal(gh, number, journal.context["digest"], journal.login, journal.secret,
                           lane=lane, task=getattr(journal, "task", None)) for lane in LANES}
    cap = round(COMPETE_SHARE * task_usd, 2)
    out: dict = {"competition_budget_usd": cap}
    main_journal = runner.journal
    runner.revision = None
    runner.budget_key = key
    try:
        for _ in range(2 * 2 * MAX_ATTEMPTS + 1):
            entrants = {lane: Entrant(lanes[lane].read()) for lane in LANES}
            spent = round(sum(e.charged_usd for e in entrants.values()), 4)
            out["competition_spent_usd"] = spent
            # Builds first, so neither entrant's judgement can inform the other build.
            todo = next(((lane, READY) for lane in LANES if entrants[lane].state == "build"), None)
            todo = todo or next(((lane, JUDGE) for lane in LANES
                                 if entrants[lane].state == "judge"), None)
            if todo and spent < cap:
                lane, stage = todo
                entrant = entrants[lane]
                provider = judge if stage == JUDGE else builders[LANES.index(lane)]
                paused = _stage(gh, runner, store, project, task, key, lane, lanes[lane],
                                entrant, stage, provider, peers[provider.vendor], cap, spent,
                                _limit_task)
                if paused:
                    out["paused_by_control"] = paused
                    return out
                continue
            if any(e.state == "unjudged" for e in entrants.values()):
                raise AppAuthError("the competition's judge could not complete; human decision needed")
            records = []
            for lane in LANES:
                e = entrants[lane]
                forfeit = ("builder gave up" if e.withdrawn
                           else "no build after every attempt" if e.state == "forfeit"
                           else None if e.state == "judged" else "competition budget spent")
                lines = files = None
                if e.head and not forfeit:
                    lines, files = diff_size(gh, runner.base_branch, e.head)
                records.append(_record(e, lane, lines, files, forfeit))
            scored = score(records)
            winner = next((e for e in scored if e["winner"]), None)
            out["competition"] = scored
            comment = ("Competing implementations: two vendors built this task separately and "
                       f"`{judge.vendor}` judged each one blind.\n\n{table(scored)}\n\n"
                       "Points: tests 40 (builder and judge test runs pass, else disqualified), "
                       "review 40 (a rejection scores 30 less 10 per finding), diff size 20 "
                       "(smallest qualifying diff scores 20). ")
            if winner is None:
                gh.write("POST", f"/issues/{number}/comments", {"body": comment + (
                    "Neither entrant qualified, so nothing goes forward and a human decides.")})
                raise AppAuthError("neither competing implementation qualified; human decision needed")
            winning = entrants[winner["lane"]]
            journal.write({"action": "compete", "stage": READY, "vendor": winning.vendor,
                           "peer": winning.peer, "result": winning.head, "tests_passed": True,
                           "usd": round(spent, 6), "branch": winning.branch,
                           "scores": scored})
            gh.write("POST", f"/issues/{number}/comments", {"body": comment + (
                f"Only the winner, `{winning.vendor}` at `{winning.head}`, goes forward on "
                f"`{task.branch}`. It still needs two independent reviews and exact-head CI "
                f"before it merges into `{runner.base_branch}`; the other entrant is never "
                f"merged. With three vendors those reviews come from the losing builder "
                f"and from `{judge.vendor}`, which already judged this exact head, so they "
                "are not fresh opinions; the human approver should weigh them accordingly. "
                f"The competition cost ${spent:.2f} of the task's ${task_usd:.2f} "
                "budget.")})
            out["competition_winner"] = winning.vendor
            return out
        raise AppAuthError("the competition did not settle within its bounded stage count")
    finally:
        runner.journal, runner.budget_key = main_journal, None


def _stage(gh, runner, store, project, task, key, lane, journal, entrant, stage, provider, peer,
           cap, spent, limit_task):
    """One entrant stage through the normal runner: same stops, controls,
    leases, offline tests, signing and per-call budget limit."""
    lane_key = f"{key}~{lane}"
    attempts = entrant.builds if stage == READY else entrant.judgings
    attempt = len(attempts) + 1
    if attempts and attempts[-1]["vendor"] != provider.vendor:
        raise AppAuthError("the assigned competition vendor is unavailable")
    gate = getattr(getattr(provider, "budget", None), "control", None)
    if gate is not None:
        reason = (gate.execution_block(project_of(key, gate.repos), peer.id)
                  or gate.request_block(provider.name, provider.model,
                                        FUNCTION_OF_STAGE.get(stage), key, peer.id))
        if reason:
            return reason
    # Charged to the task: the competition may spend only its share of it.
    # Charged to the parent task, so its budget and any administrator per-task
    # limit cover both entrants and the later cycle together. The lane key only
    # separates the entrants' leases and independence.
    limit_task(getattr(provider, "budget", None), key, cap, spent)
    branch = lane_branch(task.issue, provider.vendor, attempt) if stage == READY else entrant.branch
    intent = {"action": "start", "stage": stage, "head": entrant.head if stage == JUDGE else None,
              "attempt": attempt, "vendor": provider.vendor, "peer": peer.id}
    if stage == READY:
        intent["branch"] = branch
    touches = [(entrant.peer, entrant.vendor, READY)] if stage == JUDGE else []
    store.restore(lane_key, stage, intent["head"], touches)
    claim = store.claim(peer.id, peer.vendor, {lane_key: 0})
    if claim is None:
        raise AppAuthError("competition lease unavailable")
    runner.journal, runner.intent = journal, intent
    journal.write(intent)
    lane_task = dataclasses.replace(task, branch=branch, pr=None)
    try:
        result = runner._run_stage(provider, lane_task, Job(
            claim.key, claim.stage, claim.head_sha, claim.fence, claim.peer))
    except ControlBlocked as exc:
        journal.write({**intent, "action": "released"})
        store.release(claim, exc.reason)
        return exc.reason
    except Exception as exc:  # an unsigned attempt: charged, retried within its bound
        runner.events.append({"stage": stage, "status": "error", "failure": type(exc).__name__,
                              "lane": lane})
        return None
    if result.outcome != PASS:
        runner.events.append({"stage": stage, "status": "competition attempt not passed",
                              "lane": lane})
    return None
