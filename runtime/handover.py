"""Authenticated, durable handoff records for the paid Ledger's Lab pilot."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re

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
MAX_FINDINGS = 2000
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
    def __init__(self, gh, issue: int, digest: str, login: str, secret: bytes):
        if len(secret) < 32:
            raise ValueError("pilot handover signing secret must be at least 32 bytes")
        self.gh, self.login, self.secret = gh, login, secret
        self.context = {"repo": gh.repo.lower(), "issue": issue, "digest": digest}
        self.path = f"/issues/{issue}/comments"

    def _mac(self, payload: bytes) -> str:
        return hmac.new(self.secret, b"ledgerslab-pilot-v1\0" + payload, "sha256").hexdigest()

    def write(self, record: dict) -> None:
        payload = canonical({**record, **self.context})
        encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        marker = f"<!-- ll-pilot-v1 {encoded} {self._mac(payload)} -->"
        self.gh.write("POST", self.path, {"body": marker})

    def read(self) -> list[dict]:
        records = []
        for page in range(1, 11):
            comments = self.gh.get(f"{self.gh.base}{self.path}?per_page=100&page={page}")
            for comment in comments:
                if (comment.get("user") or {}).get("login") != self.login:
                    continue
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
                if any(data.get(key) != value for key, value in self.context.items()):
                    continue
                records.append(data)
            if len(comments) < 100:
                return records
        raise AppAuthError("pilot journal exceeds safe pagination limit")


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
        self.interrupted = False  # the last record is a stage intent with no outcome
        self.round_limit = MAX_ROUNDS
        self.recruits: list[str] = []  # vendors recruited as builder, in order
        self.exhausted = False  # rejected because every allowed round was used
        self.discarded = None  # set by a recruitment: the head it replaced
        self.attacks: list[dict] = []  # red-team tests that broke a version, oldest first
        self.redteam_head = None  # the head the red team last failed to break
        self.verified_head = None  # the head the final verifier last passed
        self.inconclusive = False  # red-team evidence could not be established
        self.spent_usd = 0.0  # signed stage costs so far, across every run
        self._starts = self._settled = 0  # stage attempts begun / with a signed cost

        for event in records:
            stage = event["stage"]
            if event.get("action") == "recruit":
                self._recruit(event)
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
                        or event["vendor"] in self.excluded(stage)):
                    raise AppAuthError("pilot journal violates reviewer independence")
                attempts.append(event)
                self._starts += 1
            elif (not attempts or any(attempts[-1][key] != event[key] for key in
                                      ("attempt", "vendor", "peer", "head"))):
                raise AppAuthError("pilot handoff has no matching stage intent")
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
        return self.spent_usd + unsettled * max(average, UNSETTLED_STAGE_USD)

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
        self.discarded = self.head  # the stuck builder's last signed head
        self.head = event["base"]
        self.round_limit += RECRUIT_ROUNDS
        self.round += 1
        self.findings = consolidated(self.history)
        self.stage, self.rejected, self.exhausted, self.interrupted = READY, False, False, False
        self.touches = []
        self.attempts = {s: [] for s in STAGES}

    def excluded(self, stage: str) -> set[str]:
        """Vendors that may not take ``stage``: anyone involved so far, and for
        the red team anyone who wrote the change (a legacy verifier may attack)."""
        return {vendor for _, vendor, st in self.touches
                if stage != REDTEAM or st in AUTHOR_STAGES}

    def store_touches(self) -> list[tuple[str, str, str]]:
        """Touches as the lease queue should see them for the current stage."""
        if self.stage == REDTEAM:
            return [t for t in self.touches if t[2] in AUTHOR_STAGES]
        return list(self.touches)

    @property
    def builder(self) -> str | None:
        """The recruited builder's vendor, or None for the team's usual builder."""
        return self.recruits[-1] if self.recruits else None

    def next_intent(self, vendor: str, peer: str) -> dict:
        attempts = self.attempts[self.stage]
        if self.inconclusive:
            raise AppAuthError("red-team evidence was inconclusive; a human must review it")
        if self.rejected or len(attempts) >= MAX_ATTEMPTS:
            raise AppAuthError("pilot requires human intervention after rejection or retry limit")
        assigned = attempts[-1]["vendor"] if attempts else None
        if (assigned and vendor != assigned) or vendor in self.excluded(self.stage):
            raise AppAuthError("pilot cannot reassign a review to an involved vendor")
        return {"action": "start", "stage": self.stage, "head": self.head,
                "attempt": len(attempts) + 1, "vendor": vendor, "peer": peer}
