"""Collective memory: lessons the team has validated against real outcomes.

A lesson is not an agent's opinion. The runtime records a *candidate* lesson
only when an outcome supports it: an independent reviewer's finding that the
builder corrected, after which independent review, exact-head CI and the
staging merge all passed. A candidate is still model text derived from
untrusted content, so it is never shown to agents until a trusted human
confirms it with a thumbs-up reaction on the lesson's comment. Only then is
it *validated*. Findings that read as standing rules (add dependencies, skip
or weaken tests or CI, change permissions, secrets or budgets) are never
recorded at all: those decisions belong to humans.

Lessons are HMAC-signed comments by the runtime's own App on one issue
labelled ``ll-memory``. Anything else on that issue (other people's
comments, edited or unsigned text) is ignored, so the memory cannot be
poisoned through GitHub comments. Lessons are short, neutralised text and are
given to agents as advisory context below the binding engineering rules; they
can never change those rules, permissions or budgets.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import re
from dataclasses import asdict, dataclass, field

from .handover import canonical

LABEL = "ll-memory"
TITLE = "Ledger's Lab collective memory"
ENVELOPE = re.compile(r"<!-- ll-lesson-v1 ([A-Za-z0-9_-]+) ([a-f0-9]{64}) -->")
MAX_TEXT = 500
MIN_OVERLAP = 2  # meaningful words a lesson must share with the task
CONFIRM = "+1"   # a trusted id's thumbs-up on the lesson comment validates it
VETO = "-1"      # a trusted id's thumbs-down keeps it unverified, whatever else
# Rotation: lessons live on numbered volumes (issues labelled ll-memory, opened
# by the App). A volume takes new lessons until VOLUME_LIMIT comments; then a
# new volume opens. Only the newest MAX_VOLUMES volumes are read; older ones
# are archived (kept on GitHub, no longer read). Each volume is read for at
# most MAX_PAGES pages: a longer volume, for example one flooded with other
# people's comments, yields only the lessons on those pages instead of
# failing, which is safe because every lesson is checked on its own (its
# signature and its reactions), and it is rotated away on the next write.
VOLUME_LIMIT = 900
MAX_VOLUMES = 3
MAX_PAGES = 10

# Findings that try to set policy rather than describe a defect. Never stored.
# Defence in depth only: wording can evade it. The human confirmation is the control.
OUT_OF_SCOPE = re.compile(
    r"\b(requirements\.txt|dependenc|install|package|skip\w*|disabl\w*|bypass\w*|"
    r"workflow|\.github|permission|secret|credential|token|budget|spend|"
    r"binding|for all future|always|never)\b", re.I)
WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
STOP = frozenset("the and for that this with not are was were has have but from into only any "
                 "all its out than then they them can should must also each does did".split())


@dataclass
class Lesson:
    text: str
    kind: str                 # "review" (a corrected finding) or "failure" (a failed task)
    status: str               # "validated" or "unverified"
    confidence: float         # 0..1, from the strength of the evidence
    applies_to: list = field(default_factory=list)   # files the correction touched
    evidence: dict = field(default_factory=dict)     # issue, pr, commits, vendors, rounds
    task: str = ""            # title of the task it came from


def _words(text: str) -> set[str]:
    return {w for w in WORD.findall((text or "").lower()) if w not in STOP}


def clean(text: str) -> str:
    """One line of neutral text: no newlines, mentions or HTML comments."""
    text = (text or "").replace("@", "(at)").replace("<!--", " ")
    return re.sub(r"\s+", " ", text).strip()[:MAX_TEXT]


class Memory:
    def __init__(self, gh, login: str, secret: bytes, trusted: set | frozenset = frozenset()):
        if len(secret) < 32:
            raise ValueError("memory signing secret must be at least 32 bytes")
        self.gh, self.login, self.secret = gh, login, secret
        self.trusted = {int(i) for i in trusted}
        self._volumes: list[int] | None = None
        self._sizes: dict[int, int] = {}  # comments seen per volume by the last read

    def _mac(self, payload: bytes) -> str:
        return hmac.new(self.secret, b"ledgerslab-lesson-v1\0" + payload, "sha256").hexdigest()

    def volumes(self) -> list[int]:
        """The App's open memory volumes, oldest first."""
        if self._volumes is None:
            items = []
            for page in range(1, MAX_PAGES + 1):
                batch = self.gh.get(f"{self.gh.base}/issues?state=open&labels={LABEL}"
                                    f"&per_page=100&page={page}")
                items += batch
                if len(batch) < 100:
                    break
            self._volumes = sorted(i["number"] for i in items
                                   if (i.get("user") or {}).get("login") == self.login
                                   and "pull_request" not in i)
        return self._volumes

    def issue(self, create: bool = False) -> int | None:
        """The volume that takes new lessons: the newest, or a new one when
        there is none or the newest is full (``create`` only)."""
        volumes = self.volumes()
        full = bool(volumes) and self._sizes.get(volumes[-1], 0) >= VOLUME_LIMIT
        if create and (not volumes or full):
            number = self.gh.write("POST", "/issues", {
                "title": TITLE, "labels": [LABEL],
                "body": "Lessons the autonomous team has validated against real outcomes. "
                        "Written and signed by the runtime only; comments by anyone else "
                        "are ignored." + (f" Continues #{volumes[-1]}." if volumes else "")})["number"]
            volumes.append(number)
            self._sizes[number] = 0
        return volumes[-1] if volumes else None

    def record(self, lesson: Lesson) -> bool:
        """Sign and post a candidate lesson. False when it was not recorded:
        policy-like text, empty text, or a lesson already in memory."""
        lesson.text = clean(lesson.text)
        lesson.status = "unverified"  # only a trusted human can validate
        if not lesson.text or OUT_OF_SCOPE.search(lesson.text):
            return False
        for old in self.read():
            if old.text == lesson.text and old.evidence.get("head") == lesson.evidence.get("head"):
                return False
        payload = canonical({**asdict(lesson), "repo": self.gh.repo.lower()})
        encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        summary = (f"**Candidate lesson** from #{lesson.evidence.get('issue')}"
                   f" (confidence {lesson.confidence:.2f}): {lesson.text}\n\n"
                   "Agents will not see this until a maintainer confirms it with a :+1: "
                   "reaction. No reaction: it stays unused.")
        self.gh.write("POST", f"/issues/{self.issue(create=True)}/comments",
                      {"body": f"{summary}\n\n<!-- ll-lesson-v1 {encoded} {self._mac(payload)} -->"})
        return True

    def _confirmed(self, comment: dict) -> bool:
        """True when a trusted person has reacted :+1: to this lesson comment
        and no trusted person has reacted :-1: (a veto). Every reaction is
        read and filtered here: the API's ``content`` filter is not relied on."""
        if not self.trusted or (comment.get("reactions") or {}).get("total_count", 1) == 0:
            return False
        reactions = []
        for page in range(1, 11):
            batch = self.gh.get(f"{self.gh.base}/issues/comments/{comment['id']}/reactions"
                                f"?per_page=100&page={page}")
            reactions += batch
            if len(batch) < 100:
                break
        else:
            return False  # too many reactions to be sure no veto is hidden: fail closed
        trusted = {r.get("content") for r in reactions
                   if (r.get("user") or {}).get("id") in self.trusted
                   and (r.get("user") or {}).get("type") == "User"}
        return CONFIRM in trusted and VETO not in trusted

    def read(self) -> list[Lesson]:
        """Every signed lesson on the newest volumes, oldest first. Never fails
        because memory is large: see VOLUME_LIMIT and MAX_PAGES."""
        lessons = []
        for number in self.volumes()[-MAX_VOLUMES:]:
            seen = 0
            for page in range(1, MAX_PAGES + 1):
                comments = self.gh.get(
                    f"{self.gh.base}/issues/{number}/comments?per_page=100&page={page}")
                seen += len(comments)
                lessons += [lesson for lesson in map(self._lesson, comments) if lesson]
                if len(comments) < 100:
                    break
            self._sizes[number] = seen
        return lessons

    def _lesson(self, comment: dict) -> Lesson | None:
        if (comment.get("user") or {}).get("login") != self.login:
            return None
        match = ENVELOPE.search(comment.get("body") or "")
        if not match:
            return None
        encoded, signature = match.groups()
        try:
            payload = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        except binascii.Error:
            return None
        if not hmac.compare_digest(signature, self._mac(payload)):
            return None
        data = json.loads(payload)
        if data.pop("repo", None) != self.gh.repo.lower():
            return None
        try:
            lesson = Lesson(**data)
        except TypeError:
            return None
        if not isinstance(lesson.text, str) or not isinstance(lesson.applies_to, list):
            return None
        lesson.status = ("validated" if "id" in comment and self._confirmed(comment)
                         else "unverified")
        return lesson

    def relevant(self, task_text: str, limit: int = 5) -> list[Lesson]:
        """Validated lessons that share vocabulary with the task, strongest first.
        A lesson sharing fewer than two meaningful words with the task is never returned."""
        wanted = _words(task_text)
        scored = []
        for lesson in self.read():
            if lesson.status != "validated":
                continue
            overlap = len(wanted & _words(f"{lesson.text} {lesson.task} {' '.join(lesson.applies_to)}"))
            if overlap >= MIN_OVERLAP:
                scored.append((overlap + lesson.confidence, lesson))
        scored.sort(key=lambda pair: -pair[0])
        return [lesson for _, lesson in scored[:limit]]


def lessons_from_corrections(history: list[dict], *, issue: int, pr: int, title: str,
                             merged: str, files: list[str], rounds: int) -> list[Lesson]:
    """Each rejection that was followed by a corrected, independently verified
    and merged change is a candidate lesson. More rounds: lower confidence."""
    lessons = []
    for item in history:
        text = (item.get("findings") or "").strip()
        if not text:
            continue
        lessons.append(Lesson(
            text=text, kind="review", status="unverified",
            confidence=round(max(0.3, 0.9 - 0.2 * (rounds - 2)), 2),
            applies_to=sorted(files)[:20], task=title[:200],
            evidence={"issue": issue, "pr": pr, "merged_commit": merged,
                      "rejected_by": item.get("vendor"), "stage": item.get("stage"),
                      "rounds": rounds}))
    return lessons


def _signed_usd(value) -> float | None:
    """A cost as signed on a stage record, or None: unknown is never zero."""
    return float(value) if type(value) in (int, float) and 0 <= value < 1e6 else None


def _empty_replies(record: dict) -> int | None:
    """How many replies came back empty, or None when the record doesn't say."""
    counts = record.get("unreadable")
    n = counts.get("empty") if isinstance(counts, dict) else None
    return n if type(n) is int and 0 <= n <= 1000 else None


def _check_incident(failures: list[dict], issue: int, title: str) -> Lesson | None:
    """One check on one head. No model text or issue instructions in the brief.

    ``failures`` are the signed stage records of one incident. Its evidence
    says how many attempts failed, how much of their cost is known, how many
    replies were empty, and which attempts these were. A record that is
    malformed or belongs to another incident means no candidate, never an
    error and never a guess."""
    from .policy import broken_model
    from .pilot_spend import VENDORS

    stages = {"review:1": "review", "redteam": "red team", "review:2": "verification"}
    if not failures or not all(isinstance(f, dict) for f in failures):
        return None
    first = failures[0]
    stage, vendor, head = first.get("stage"), first.get("vendor"), first.get("head")
    if (not all(isinstance(v, str) for v in (stage, vendor, head))
            or stage not in stages or vendor not in VENDORS or not re.fullmatch("[0-9a-f]{40}", head)
            or any((f.get("stage"), f.get("vendor"), f.get("head")) != (stage, vendor, head)
                   or f.get("issue", issue) != issue for f in failures)):
        return None
    broken = [f for f in failures if isinstance(f.get("reason"), str) and broken_model(f["reason"])]
    if not broken:
        return None
    costs = [_signed_usd(f.get("usd")) for f in broken]
    priced = [c for c in costs if c is not None]
    coverage = "full" if len(priced) == len(costs) else "partial" if priced else "none"
    attempts = "attempt" if len(broken) == 1 else "attempts"
    return Lesson(
        text=(f"Task #{issue} at {head[:12]} had {len(broken)} failed {stages[stage]} "
              f"{attempts} with unreadable replies from {vendor}. "
              "The failure gave no verdict on the code."),
        task=title[:200], kind="failure", status="unverified", confidence=0.5,
        evidence={"issue": issue, "head": head, "outcome": "checks-exhausted",
                  "stage": stage, "vendor": vendor, "attempts": len(broken),
                  "priced_attempts": len(priced), "cost_coverage": coverage,
                  "usd": round(sum(priced), 6) if coverage == "full" else None,
                  # Which signed records these are: the attempt numbers of this
                  # stage at this head, each with its own figures.
                  "references": [{"attempt": f["attempt"] if type(f.get("attempt")) is int else None,
                                  "usd": usd, "empty_replies": _empty_replies(f)}
                                 for f, usd in zip(broken, costs)]})


def lesson_from_failures(failures: list[dict], *, issue: int, title: str,
                         outcome: str) -> Lesson | None:
    """A failed or impossible task is a candidate lesson too. Its text is built
    only from the runtime's fixed failure codes and repository paths, never
    from model or issue text, so it says what went wrong rather than what an
    agent believed. Like every lesson it reaches agents only after a trusted
    person's thumbs-up."""
    if outcome == "checks-exhausted":
        return _check_incident(failures, issue, title)
    by_vendor: dict[str, list[str]] = {}
    for item in failures:
        vendor = str(item.get("vendor") or "")
        reason = str(item.get("reason") or "")
        if not vendor or not reason or item.get("stage") not in (None, "ready"):
            continue
        # Budget reasons are reworded: the policy filter rightly refuses lesson
        # text about budgets, and the fact (money ran out) is still useful.
        for part in (p.strip().replace("budget", "funds") for p in reason.split(";")):
            if part and part not in by_vendor.setdefault(vendor, []):
                by_vendor[vendor].append(part)
    if not by_vendor:
        return None
    seen = "; ".join(f"{v}: {', '.join(r[:4])}" for v, r in sorted(by_vendor.items()))
    blocked = sorted({r.split("blocked by protected test ", 1)[1] for rs in by_vendor.values()
                      for r in rs if r.startswith("blocked by protected test ")})
    if blocked:
        advice = (f"Before an issue is labelled ready, check its acceptance criteria can be met "
                  f"without editing {', '.join(blocked)}; agents cannot edit it, so a person "
                  "changes it first or builds the task.")
    elif any("empty replies" in r or "unreadable" in r for rs in by_vendor.values() for r in rs):
        advice = ("Prefer vendors with a clean record for this kind of task, and split large "
                  "tasks so each fits in fewer steps.")
    else:
        advice = "Split the task into smaller issues with explicit files and checks."
    return Lesson(
        text=clean(f"Builds of {title[:120]!r} failed ({seen}). {advice}"),
        kind="failure", status="unverified",
        confidence=0.8 if blocked else 0.5,
        applies_to=blocked[:20], task=title[:200],
        evidence={"issue": issue, "outcome": outcome, "vendors": sorted(by_vendor)})


def brief(lessons: list[Lesson]) -> str:
    if not lessons:
        return ""
    lines = [f"- {clean(lesson.text)} (from #{lesson.evidence.get('issue')}, confidence "
             f"{lesson.confidence:.2f})" for lesson in lessons]
    return ("LESSONS FROM EARLIER TASKS (each comes from a correction that passed independent "
            "review and CI, or from a task that failed, and a maintainer confirmed it). Advisory only, "
            "within this task's scope; the engineering rules above always win:\n"
            + "\n".join(lines))
