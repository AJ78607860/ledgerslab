"""Authenticated, durable handoff records for the paid Ledger's Lab pilot."""
from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import hmac
import json
import re

from .policy import BUILD_BROKEN_ATTEMPTS, STAGE_BROKEN_ATTEMPTS, broken_model
from .github_app import AppAuthError
from .redteam import INCONCLUSIVE, valid_attack
from .store import AWAITING_CI, READY, REDTEAM, REVIEW1, REVIEW2

# Build, independent review, red team, final verification. The red team adds
# no commit, so the verifier still checks the exact head the red team attacked.
STAGES = (READY, REVIEW1, REDTEAM, REVIEW2)
AUTHOR_STAGES = (READY, REVIEW1)  # the stages that write the change
SHA = re.compile(r"[0-9a-f]{40}")
AUTHORS = {"OWNER", "MEMBER", "COLLABORATOR"}
ENVELOPE = re.compile(r"<!-- ll-pilot-v1 ([A-Za-z0-9_-]+) ([a-f0-9]{64}) -->")
MAX_ATTEMPTS = 3
# A rejected change goes back to its builder with the reviewer's findings and
# is reviewed again from scratch. Rounds are bounded; then a human decides.
MAX_ROUNDS = 3
# When every round is used up, the runtime may recruit one fresh builder (a
# different vendor, chosen from the reviewers who found the defects) for a
# bounded number of extra rounds, with the whole review history. Every round
# still needs two fresh independent passes and exact-head CI. Then a human.
MAX_RECRUITS = 1
RECRUIT_ROUNDS = 2
# A builder that cannot finish the build stage within its attempts (no signed
# result: unreadable replies, the step limit, failing tests, a crash) is
# replaced by a different vendor that has not failed this task, at most
# MAX_FAILOVERS times per task. Each failover is signed, budget-checked and
# leaves vendors other than the builder as independent reviewers (with the
# core three, the two others). Then a human.
MAX_FAILOVERS = 2
# A review, red-team or verification stage stalls on one signed failure for
# empty or unreadable replies, or after all attempts fail for other reasons
# (e.g. step limit or crash). Once per stage per round, an independent vendor
# can take over. The failed vendor cannot take that stage back in this round.
MAX_REASSIGNS = 1
# Plain names for the stages, in comments and pause reasons people read.
STAGE_WORDS = {REVIEW1: "review", REDTEAM: "red team", REVIEW2: "final check"}
MAX_FINDINGS = 2000
# A builder's working notes, signed into its "passed" record and handed to the
# builder of the next round only (never to reviewers, who stay independent).
MAX_HANDOVER_NOTES = 12
MAX_HANDOVER_NOTE = 400


def handover_notes(raw) -> list[str]:
    """Notes from a signed record, re-validated: strings only, bounded."""
    if not isinstance(raw, list):
        return []
    return [n[:MAX_HANDOVER_NOTE] for n in raw if isinstance(n, str) and n.strip()][-MAX_HANDOVER_NOTES:]
UNSETTLED_STAGE_USD = 0.5  # charged for a stage attempt with no signed cost
PILOT_ENVIRONMENT = "ledgerslab-paid-dispatch"


def canonical(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def task_digest(repository: str, issue: dict) -> str:
    """Approval binds the exact title and body, author, issue and repository."""
    identity = {"repo": repository.lower(), "number": issue["number"], "id": issue["id"],
                "author": issue["user"]["id"], "title": issue["title"],
                "body": issue.get("body") or ""}
    return hashlib.sha256(canonical(identity)).hexdigest()


# A task's own budget line (``workforce.task_budget`` reads the same pattern).
# Spaces and tabs only, never newlines, so the scope sets aside this one line
# and nothing around it, and the match stays linear on any body. A carriage
# return before the newline is allowed: issues written on GitHub's web form
# end their lines with \r\n.
BUDGET_LINE = re.compile(r"^[ \t]*budget:[ \t]*\$?[ \t]*(\d+(?:\.\d+)?)[ \t]*\r?$", re.I | re.M)
# Stands in for a budget line in ``task_scope``. The NUL characters keep it
# from colliding with anything a person can type into an issue.
_SET_ASIDE = "\0budget set aside\0"


def task_scope(repository: str, issue: dict) -> str:
    """Which signed journal a task reads: the same identity as ``task_digest``
    with every ``Budget: $N`` line set aside. Raising (or lowering) a paused
    task's budget therefore keeps its journal: the signed head, the attempts
    and the spend so far all still count. Any other edit to the title or body
    is a new task, with a new journal, as before. Approval is unchanged: it
    still binds the exact text, budget included (``task_digest``)."""
    identity = {"repo": repository.lower(), "number": issue["number"], "id": issue["id"],
                "author": issue["user"]["id"], "title": issue["title"],
                "body": BUDGET_LINE.sub(_SET_ASIDE, issue.get("body") or ""),
                "scope": "instructions-without-budget-v2"}
    return hashlib.sha256(canonical(identity)).hexdigest()


def _amounts():
    """Budget amounts as people write them: whole dollars up to 1,000, and
    amounts with one or two decimal places under 100."""
    yield from (str(n) for n in range(1001))
    yield from (f"{n}.{d}" for n in range(100) for d in range(10))
    yield from (f"{n}.{d:02d}" for n in range(100) for d in range(100))


@functools.lru_cache(maxsize=64)
def _legacy_digests(repository: str, number: int, issue_id: int, author: int, title: str,
                    body: str) -> frozenset:
    """Records signed before ``task_scope`` existed carry only ``task_digest``
    of the text at the time. They belong to this task's journal when that text
    differs from today's only in the amount on its single budget line. The
    amounts are searched within ``_amounts()``: anything else is not
    recognised, and the task pauses for a person exactly as it did before."""
    lines = list(BUDGET_LINE.finditer(body))
    if len(lines) != 1:
        return frozenset()
    start, end = lines[0].span(1)
    issue = {"number": number, "id": issue_id, "user": {"id": author}, "title": title}
    return frozenset(task_digest(repository, {**issue, "body": body[:start] + amount + body[end:]})
                     for amount in _amounts())


def approved_issue(gh, number: int, digest: str, authors: set[int]) -> dict:
    issue = gh.get(f"{gh.base}/issues/{number}")
    user = issue.get("user") or {}
    if (number == 8 or issue.get("number") != number or issue.get("state") != "open"
            or "pull_request" in issue or issue.get("author_association") not in AUTHORS
            or user.get("type") != "User" or user.get("id") not in authors
            or len(issue.get("body") or "") > 8000):
        raise AppAuthError("issue is ineligible for the Ledger’s Lab pilot")
    if not hmac.compare_digest(task_digest(gh.repo, issue), digest):
        raise AppAuthError("issue instructions differ from the approved digest")
    return issue


class Journal:
    """Signed records on the issue. ``lane`` separates the records of one
    competing entrant (see ``compete.py``) from the task's main cycle: each
    journal reads only its own lane, and the main journal has none.

    ``task`` (the issue as read now) scopes the journal by ``task_scope``:
    records signed for the same instructions under another budget amount are
    read too, and every record written carries the scope. Without it, only
    records with this exact ``digest`` are read, as before (missions, whose
    signed approval binds the exact text)."""

    def __init__(self, gh, issue: int, digest: str, login: str, secret: bytes,
                 lane: str | None = None, task: dict | None = None):
        if len(secret) < 32:
            raise ValueError("pilot handover signing secret must be at least 32 bytes")
        if task is not None and task.get("number") != issue:
            raise ValueError("journal task does not match its issue")
        self.gh, self.login, self.secret, self.lane = gh, login, secret, lane
        self.task = task
        self.context = {"repo": gh.repo.lower(), "issue": issue, "digest": digest}
        if lane is not None:
            self.context["lane"] = lane
        self.scope = task_scope(gh.repo, task) if task is not None else None
        self.path = f"/issues/{issue}/comments"

    def _belongs(self, data: dict) -> bool:
        """This task, this lane, and either the exact approved text or the same
        instructions under another budget amount."""
        if (data.get("repo") != self.context["repo"] or data.get("issue") != self.context["issue"]
                or data.get("lane") != self.lane):
            return False
        if data.get("digest") == self.context["digest"]:
            return True
        if self.scope is None:
            return False
        if "scope" in data:
            return data["scope"] == self.scope
        task = self.task
        return data.get("digest") in _legacy_digests(
            self.gh.repo.lower(), task["number"], task["id"], task["user"]["id"], task["title"],
            task.get("body") or "")

    def _mac(self, payload: bytes) -> str:
        return hmac.new(self.secret, b"ledgerslab-pilot-v1\0" + payload, "sha256").hexdigest()

    def write(self, record: dict) -> None:
        scope = {"scope": self.scope} if self.scope is not None else {}
        payload = canonical({**record, **self.context, **scope})
        encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        marker = f"<!-- ll-pilot-v1 {encoded} {self._mac(payload)} -->"
        self.gh.write("POST", self.path, {"body": marker})

    def read(self, since: float | None = None, timed: bool = False) -> list:
        """Verified records, oldest first. ``since`` (a Unix time) keeps only
        those posted at or after it; ``timed`` returns ``(record, posted_at)``
        pairs. Both are for spend over a window, never for replay."""
        records = []
        for page in range(1, 11):
            comments = self.gh.get(f"{self.gh.base}{self.path}?per_page=100&page={page}")
            for comment in comments:
                if (comment.get("user") or {}).get("login") != self.login:
                    continue
                if since is not None and _posted(comment) < since:
                    continue
                at = _posted(comment)
                body = comment.get("body") or ""
                match = ENVELOPE.fullmatch(body)
                if not match:
                    continue
                encoded, signature = match.groups()
                try:
                    payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
                except binascii.Error:
                    continue
                if not hmac.compare_digest(signature, self._mac(payload)):
                    continue
                data = json.loads(payload)
                if not isinstance(data, dict) or not self._belongs(data):
                    continue
                records.append((data, at) if timed else data)
            if len(comments) < 100:
                return records
        raise AppAuthError("pilot journal exceeds safe pagination limit")


def _posted(comment: dict) -> float:
    """A comment's creation time; unreadable counts as now (never excluded)."""
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(comment["created_at"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError):
        return float("inf")


def _usd(event: dict) -> float:
    usd = event.get("usd", 0.0)
    if type(usd) not in (int, float) or not 0 <= usd < 1e6:
        raise AppAuthError("pilot journal records an invalid cost")
    return float(usd)


def consolidated(history: list[dict]) -> str:
    """Every earlier review, oldest first, for a recruited builder: the team's
    shared record of what was tried and what was wrong."""
    parts = [f"Round {i}: {item['stage']} by {item['vendor']}: {item['findings']}"
             for i, item in enumerate(history, 1)]
    text = "\n".join(parts)
    return text[-MAX_FINDINGS * 2:]


class Handover:
    """Replay attempts and handoffs. Unattributed branch changes stop the pilot.

    A rejection starts a new round on the same branch: the stage returns to
    build (a revision of the current head), independence is checked afresh
    within the round, and the reviewer's signed findings go to the builder.
    """

    def __init__(self, records: list[dict]):
        self.stage = READY
        self.head = None
        self.touches = []
        self.attempts: dict[str, list[dict]] = {stage: [] for stage in STAGES}
        self.rejected = False
        self.round = 0
        self.findings: str | None = None  # None: first round, no review yet
        self.history: list[dict] = []  # rejections: stage, vendor, findings
        self.builder_notes: list[str] = []  # the latest build's signed working notes
        # Unfinished work of a failed build attempt, saved by the runtime on a
        # separate branch: {"sha", "base", "vendor", "notes"}. Only the same
        # vendor's next attempt in the same round may resume it; anything else
        # (a pass, a rejection, a failover, a recruit) sets it aside.
        self.checkpoint: dict | None = None
        self.interrupted = False  # the last record is a stage intent with no outcome
        self.round_limit = MAX_ROUNDS
        self.recruits: list[str] = []  # vendors recruited as builder, in order
        self.exhausted = False  # rejected because every allowed round was used
        self.discarded = None  # set by a recruitment: the head it replaced
        self.attacks: list[dict] = []  # red-team tests that broke a version, oldest first
        self.redteam_head = None  # the head the red team last failed to break
        self.verified_head = None  # the head the final verifier last passed
        self.inconclusive = False  # red-team evidence could not be established
        self.recruit_bases: list[str] = []  # signed fresh starts, oldest first
        self.failovers: list[str] = []  # vendors given the build after another failed
        self.failed_builders: list[str] = []  # vendors that used every build attempt
        # Only validated reassign "from" values, per stage in this round.
        self.reassigned: dict[str, list[str]] = {s: [] for s in STAGES}
        self.reassigned_to: dict[str, str] = {}  # per stage, this round: who it was handed to
        self._builder: str | None = None
        self.failures: list[dict] = []  # attempts that ended without a result
        # Signed failures where the model, not the task, failed (policy.broken_model),
        # at a review, red-team or final-check stage: round, head, stage, vendor,
        # reason. That vendor is not paid again for that head in that round (#193).
        self.unresponsive_routes: list[dict] = []
        # Vendors whose signed builds make up the current head since the last
        # fresh start. None of them may review it.
        self.builders: set[str] = set()
        self.spent_usd = 0.0  # signed stage costs so far, across every run
        self.competition: dict | None = None  # the signed result of a competition, if any
        self.compete_usd = 0.0  # what both competing entrants and their judge cost
        self._starts = self._settled = 0  # stage attempts begun / with a signed cost

        for event in records:
            stage = event["stage"]
            if event.get("action") not in ("start", "failed", "released"):
                self.checkpoint = None
            if event.get("action") == "recruit":
                self._recruit(event)
                continue
            if event.get("action") == "compete":
                self._compete(event)
                continue
            if event.get("action") == "failover":
                self._failover(event)
                continue
            if event.get("action") == "reassign":
                self._reassign(event)
                continue
            if (stage == REVIEW2 and self.stage == REDTEAM and not self.attempts[REDTEAM]
                    and not self.rejected):
                # Journals signed before the red team existed went straight to
                # verification; their red team runs after it, at the same head.
                self.stage = REVIEW2
            if stage != self.stage or self.rejected or stage not in self.attempts:
                raise AppAuthError("pilot journal contains an unexpected stage")
            attempts = self.attempts[stage]
            self.interrupted = event["action"] == "start"
            if event["action"] == "start":
                if (len(attempts) >= MAX_ATTEMPTS or event["attempt"] != len(attempts) + 1
                        or event["head"] != self.head
                        or not event["vendor"] or not event["peer"]
                        or (attempts and event["vendor"] != attempts[-1]["vendor"])
                        or (not attempts and self.reassigned_to.get(stage) not in (None, event["vendor"]))
                        or event["vendor"] in self.excluded(stage)):
                    raise AppAuthError("pilot journal violates reviewer independence")
                attempts.append(event)
                self._starts += 1
            elif (not attempts or any(attempts[-1][key] != event[key] for key in
                                      ("attempt", "vendor", "peer", "head"))):
                raise AppAuthError("pilot handoff has no matching stage intent")
            elif event["action"] == "failed":
                # The attempt ended without a result (fixed runtime reason
                # codes only). It still counts against the attempt bound.
                self.spent_usd += _usd(event)
                self._settled += 1
                self.failures.append({"stage": stage, "vendor": event["vendor"],
                                      "reason": str(event.get("reason") or "")[:200]})
                if (stage != READY and broken_model(event.get("reason"))
                        and event.get("budget") is not True):
                    self.unresponsive_routes.append({
                        "round": self.round, "head": self.head, "stage": stage,
                        "vendor": event["vendor"], "reason": str(event.get("reason"))[:200]})
                self.interrupted = True  # no signed result: any push is unverified
                saved = event.get("checkpoint")
                if stage == READY and SHA.fullmatch(saved or "") and event.get("checkpoint_base") \
                        and SHA.fullmatch(event["checkpoint_base"]):
                    self.checkpoint = {"sha": saved, "base": event["checkpoint_base"],
                                       "vendor": event["vendor"],
                                       "notes": handover_notes(event.get("notes"))}
                if event.get("budget") is True:
                    # A spending limit stopped it, not the model: its cost is
                    # kept, but the attempt is returned so a raised budget can
                    # resume the stage without losing the work before it.
                    attempts.pop()
                    self._starts -= 1
                    self._settled -= 1
            elif event["action"] == "released":
                # An administrator control refused the stage before any
                # change was pushed: the attempt is returned, not consumed.
                attempts.pop()
                self._starts -= 1
            elif event["action"] == "rejected":
                self.spent_usd += _usd(event)
                self._settled += 1
                findings = str(event.get("findings") or "")[:MAX_FINDINGS]
                if stage == REDTEAM:
                    if not valid_attack(event.get("attack")):
                        raise AppAuthError("pilot red-team break lacks its tests")
                    self.attacks.append(event["attack"])
                self.history.append({"stage": stage, "vendor": event["vendor"],
                                     "findings": findings})
                if stage == READY or self.round + 1 >= self.round_limit:
                    self.rejected = True
                    self.exhausted = stage != READY
                else:
                    self.round += 1
                    self.findings = findings
                    self.stage = READY
                    self.touches = []
                    self.attempts = {s: [] for s in STAGES}
                    self.reassigned = {s: [] for s in STAGES}
                    self.reassigned_to = {}
            elif event["action"] == "inconclusive":
                # The red team's run was flaky or could not be collected (or an
                # earlier break could not be re-checked). Neither a pass nor a
                # break: the task stops here for a human, with nothing resolved.
                if (stage != REDTEAM or event.get("redteam") not in INCONCLUSIVE
                        or not valid_attack(event.get("attack"))):
                    raise AppAuthError("pilot journal records an unexpected inconclusive result")
                self.spent_usd += _usd(event)
                self._settled += 1
                self.rejected = self.inconclusive = True
            elif event["action"] == "passed":
                self.spent_usd += _usd(event)
                self._settled += 1
                result = event["result"]
                if (not SHA.fullmatch(result or "")
                        or event["tests_passed"] is not True
                        or (stage == REDTEAM and event.get("redteam") != "held")
                        or (stage == REVIEW2 and result != self.head)):
                    raise AppAuthError("pilot handoff lacks exact-head test evidence")
                if stage == REDTEAM and result != self.head:
                    raise AppAuthError("pilot red team changed the head")
                self.head = result
                if stage == REDTEAM:
                    # Not a touch: the red team writes nothing into the change,
                    # so its vendor may still verify. It may never have authored.
                    self.redteam_head = result
                else:
                    self.touches.append((event["peer"], event["vendor"], stage))
                if stage == REVIEW2:
                    self.verified_head = result
                if stage == READY:
                    self.builders.add(event["vendor"])
                    self.builder_notes = handover_notes(event.get("notes"))
                index = STAGES.index(stage) + 1
                self.stage = STAGES[index] if index < len(STAGES) else AWAITING_CI
                if self.stage == REVIEW2 and self.verified_head == self.head:
                    self.stage = AWAITING_CI  # a legacy journal: verified before the red team
                if self.stage == AWAITING_CI and self.redteam_head != self.head:
                    self.stage = REDTEAM  # never to CI without a red team at this head
            else:
                raise AppAuthError("pilot journal contains an unexpected event")

    @property
    def charged_usd(self) -> float:
        """Signed costs plus an estimate for every attempt that ended without
        a signed result (a crash, a failed stage, an interrupted run): each is
        charged at the task's average signed stage cost, or a fixed estimate
        before there is one, so the task budget never undercounts them."""
        unsettled = max(0, self._starts - self._settled)
        average = self.spent_usd / self._settled if self._settled else UNSETTLED_STAGE_USD
        return (self.compete_usd + self.spent_usd
                + unsettled * max(average, UNSETTLED_STAGE_USD))

    def _compete(self, event: dict) -> None:
        """A competition's winner enters the cycle as its builder: its signed
        build, with test evidence, becomes the head, and the next stage is
        the first independent review. Only as the task's first record."""
        if (self.competition is not None or self.head is not None or self.round
                or self.recruits or self.failovers or self.failures or self.stage != READY
                or any(self.attempts[stage] for stage in STAGES)
                or not SHA.fullmatch(event.get("result") or "")
                or event.get("tests_passed") is not True
                or not event.get("vendor") or not event.get("peer")):
            raise AppAuthError("pilot journal contains an unexpected competition result")
        self.compete_usd = _usd(event)
        self.competition = event
        self._builder = event["vendor"]
        self.head = event["result"]
        self.touches.append((event["peer"], event["vendor"], READY))
        self.builders.add(event["vendor"])  # the winner wrote this head: never its reviewer
        self.stage = STAGES[STAGES.index(READY) + 1]

    @property
    def stalled(self) -> bool:
        """The build stage used every attempt without a signed result, or its
        model stopped working (runtime/policy.py): fail over now, rather than
        pay for the same broken model again."""
        if self.stage != READY or self.rejected:
            return False
        return (len(self.attempts[READY]) >= MAX_ATTEMPTS
                or self.broken_attempts(READY) >= BUILD_BROKEN_ATTEMPTS)

    def broken_attempts(self, stage: str) -> int:
        """Of this stage's current attempts, those whose model stopped working."""
        attempts = self.attempts[stage]
        if not attempts:
            return 0
        vendor = attempts[-1]["vendor"]
        recent = [f for f in self.failures if f["stage"] == stage][-len(attempts):]
        return sum(1 for f in recent if f["vendor"] == vendor and broken_model(f["reason"]))

    @property
    def failed_vendor(self) -> str | None:
        attempts = self.attempts[READY]
        return attempts[-1]["vendor"] if self.stalled and attempts else None

    def failure_reasons(self, vendor: str | None) -> str:
        """The signed reasons a vendor's build attempts failed, de-duplicated."""
        reasons = []
        for item in self.failures:
            if item["vendor"] == vendor and item["stage"] == READY and item["reason"] not in reasons:
                reasons.append(item["reason"])
        return "; ".join(reasons) or "no signed result"

    def unresponsive(self) -> set[str]:
        """Vendors whose model sent no usable answer at a review, red-team or
        final-check stage on the current head in this round (policy.broken_model,
        signed). They are not paid again for this head; a new head clears it."""
        return {r["vendor"] for r in self.unresponsive_routes
                if r["round"] == self.round and r["head"] == self.head}

    def unresponsive_reason(self, vendor: str) -> str:
        """Where and why ``vendor`` sent no usable answer on this head: signed text only."""
        seen = [r for r in self.unresponsive_routes if r["vendor"] == vendor
                and r["round"] == self.round and r["head"] == self.head]
        if not seen:
            return ""
        stages = []
        for r in seen:
            word = STAGE_WORDS.get(r["stage"], r["stage"])
            if word not in stages:
                stages.append(word)
        return (f"sent no usable answer at the {' and '.join(stages)} stage on this change "
                f"({seen[-1]['reason']})")

    @property
    def stage_stalled(self) -> bool:
        """A review, red-team or verification stage used every attempt without
        a signed result, or its vendor's model stopped working on this head
        (policy.STAGE_BROKEN_ATTEMPTS): hand it on rather than pay again."""
        if (self.stage in (READY, AWAITING_CI) or self.stage not in self.attempts
                or self.rejected or self.inconclusive):
            return False
        attempts = self.attempts[self.stage]
        return (len(attempts) >= MAX_ATTEMPTS
                or (bool(attempts) and self.broken_attempts(self.stage) >= STAGE_BROKEN_ATTEMPTS))

    @property
    def stage_failed_vendor(self) -> str | None:
        attempts = self.attempts.get(self.stage) or []
        return attempts[-1]["vendor"] if self.stage_stalled and attempts else None

    def stage_failure_reasons(self, vendor: str | None, stage: str | None = None) -> str:
        """The signed reasons a vendor's attempts at a stage failed, de-duplicated."""
        stage = stage or self.stage
        reasons = []
        for item in self.failures:
            if item["vendor"] == vendor and item["stage"] == stage and item["reason"] not in reasons:
                reasons.append(item["reason"])
        return "; ".join(reasons) or "no signed result"

    @property
    def reassigned_from(self) -> set[str]:
        """Vendors replaced this round. The journal's "vendor" is the recipient."""
        return {vendor for stage in self.reassigned.values() for vendor in stage}

    def can_reassign(self) -> bool:
        return self.stage_stalled and len(self.reassigned[self.stage]) < MAX_REASSIGNS

    def reassign_intent(self, vendor: str) -> dict:
        """Hand the stalled stage to ``vendor``, which must still be
        independent of the change, must not have failed this stage and must
        not have sent no usable answer on this head."""
        failed = self.stage_failed_vendor
        if (not self.can_reassign() or not vendor or vendor == failed
                or vendor in self.excluded(self.stage) or vendor in self.unresponsive()):
            raise AppAuthError("pilot cannot hand this stage to another vendor")
        return {"action": "reassign", "stage": self.stage, "vendor": vendor, "from": failed,
                "head": self.head, "round": self.round}

    def _reassign(self, event: dict) -> None:
        failed = self.stage_failed_vendor
        if (not self.can_reassign() or event.get("stage") != self.stage
                or event.get("head") != self.head or event.get("from") != failed
                or event.get("round") != self.round or not event.get("vendor")
                or event["vendor"] == failed or event["vendor"] in self.excluded(self.stage)):
            raise AppAuthError("pilot journal contains an unexpected stage reassignment")
        self.reassigned[self.stage].append(event["from"])
        self.reassigned_to[self.stage] = event["vendor"]
        self.attempts[self.stage] = []

    def can_failover(self) -> bool:
        return self.stalled and len(self.failovers) < MAX_FAILOVERS

    @property
    def needs_fresh_base(self) -> bool:
        """A failover after a signed build must start afresh: otherwise the
        replacement would build on the stuck builder's commits, and that
        builder, now free to review, would review mostly its own code."""
        return self.head is not None and not self.fresh_start

    def failover_intent(self, vendor: str, base: str | None = None) -> dict:
        """Give the build to ``vendor``, which has not failed this task. Before
        any signed build it starts from the same (empty) head; after one it
        starts afresh from ``base``, like a recruit, and the signed commits so
        far are set aside."""
        failed = self.failed_vendor
        if (not self.can_failover() or not vendor or vendor == failed
                or vendor in self.failed_builders
                or (self.needs_fresh_base and not SHA.fullmatch(base or ""))
                or (not self.needs_fresh_base and base is not None)):
            raise AppAuthError("pilot cannot fail over this task")
        event = {"action": "failover", "stage": READY, "vendor": vendor, "from": failed,
                 "head": self.head, "round": self.round}
        if base is not None:
            event["base"] = base
        return event

    def _failover(self, event: dict) -> None:
        failed = self.failed_vendor
        base = event.get("base")
        if (not self.can_failover() or event.get("stage") != READY
                or event.get("head") != self.head or event.get("from") != failed
                or event.get("round") != self.round or not event.get("vendor")
                or event["vendor"] == failed or event["vendor"] in self.failed_builders
                or (self.needs_fresh_base != (base is not None))
                or (base is not None and not SHA.fullmatch(base))):
            raise AppAuthError("pilot journal contains an unexpected failover")
        self.failed_builders.append(failed)
        self.failovers.append(event["vendor"])
        self._builder = event["vendor"]
        self.attempts[READY] = []
        if base is not None:
            self.discarded = self.head
            self.head = base
            self.recruit_bases.append(base)
            self.builders = set()
            if self.history:
                self.findings = consolidated(self.history)
        # interrupted stays as it was: an unsigned push by the failed builder
        # is still discarded by the interrupted-stage recovery.

    def can_recruit(self) -> bool:
        return self.exhausted and len(self.recruits) < MAX_RECRUITS

    def recruit_intent(self, vendor: str, base: str) -> dict:
        """The recruit starts afresh from ``base`` (the integration branch's
        head): the stuck builder's rejected code is discarded, so whoever
        reviews the recruit's change never reviews code they wrote."""
        if (not self.can_recruit() or vendor not in {h["vendor"] for h in self.history}
                or not SHA.fullmatch(base or "")):
            raise AppAuthError("pilot cannot recruit for this task")
        return {"action": "recruit", "stage": READY, "vendor": vendor, "head": self.head,
                "base": base, "round": self.round + 1}

    def _recruit(self, event: dict) -> None:
        if (not self.can_recruit() or event.get("head") != self.head
                or not SHA.fullmatch(event.get("base") or "")
                or event.get("round") != self.round + 1
                or event.get("vendor") not in {h["vendor"] for h in self.history}):
            raise AppAuthError("pilot journal contains an unexpected recruitment")
        self.recruits.append(event["vendor"])
        self._builder = event["vendor"]
        self.recruit_bases.append(event["base"])
        self.builders = set()
        self.discarded = self.head  # the stuck builder's last signed head
        self.head = event["base"]
        self.round_limit += RECRUIT_ROUNDS
        self.round += 1
        self.findings = consolidated(self.history)
        self.stage, self.rejected, self.exhausted, self.interrupted = READY, False, False, False
        self.touches = []
        self.attempts = {s: [] for s in STAGES}
        self.reassigned = {s: [] for s in STAGES}
        self.reassigned_to = {}

    def excluded(self, stage: str) -> set[str]:
        """Vendors that may not take ``stage``: anyone involved so far, and for
        the red team anyone who wrote the change (a legacy verifier may attack)."""
        involved = {vendor for _, vendor, st in self.touches
                    if stage != REDTEAM or st in AUTHOR_STAGES}
        if stage != READY:
            involved |= self.builders  # nobody reviews or attacks a head they built
        involved |= set(self.reassigned.get(stage) or [])  # couldn't finish it: not again
        return involved

    def store_touches(self) -> list[tuple[str, str, str]]:
        """Touches as the lease queue should see them for the current stage."""
        if self.stage == REDTEAM:
            return [t for t in self.touches if t[2] in AUTHOR_STAGES]
        return list(self.touches)

    @property
    def builder(self) -> str | None:
        """The recruited builder's vendor, or None for the team's usual builder."""
        return self._builder
        """The recruited or failed-over builder's vendor, or None for the
        team's usual builder."""
        return self._builder

    @property
    def fresh_start(self) -> bool:
        """The head is a recruitment's signed fresh base: nothing built yet."""
        return bool(self.recruit_bases) and self.head == self.recruit_bases[-1]

    def next_intent(self, vendor: str, peer: str) -> dict:
        attempts = self.attempts[self.stage]
        if self.inconclusive:
            raise AppAuthError("red-team evidence was inconclusive; a human must review it")
        if self.stage_stalled:
            failed = self.stage_failed_vendor
            raise AppAuthError(f"no vendor could finish the {STAGE_WORDS.get(self.stage, self.stage)} "
                               f"stage: `{failed}` {self.stage_failure_reasons(failed)} "
                               "(not handed on in this run)")
        if self.rejected or len(attempts) >= MAX_ATTEMPTS:
            raise AppAuthError("pilot requires human intervention after rejection or retry limit")
        assigned = attempts[-1]["vendor"] if attempts else self.reassigned_to.get(self.stage)
        if (assigned and vendor != assigned) or vendor in self.excluded(self.stage):
            raise AppAuthError("pilot cannot reassign a review to an involved vendor")
        if self.stage != READY and vendor in self.unresponsive():
            raise AppAuthError(
                f"no vendor could finish the {STAGE_WORDS.get(self.stage, self.stage)} stage: "
                f"`{vendor}` {self.unresponsive_reason(vendor)} (not paid again for this head)")
        return {"action": "start", "stage": self.stage, "head": self.head,
                "attempt": len(attempts) + 1, "vendor": vendor, "peer": peer}
