"""Collective memory: lessons the team has validated against real outcomes.

A lesson is not an agent's opinion. It is written by the runtime only when an
outcome supports it: an independent reviewer's finding becomes a *validated*
lesson when the builder corrected the change and a later independent review,
exact-head CI and the staging merge all passed. Findings that never led to a
passing change stay *unverified* and are never shown to agents.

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

from .github_app import AppAuthError
from .handover import canonical

LABEL = "ll-memory"
TITLE = "Ledger's Lab collective memory"
ENVELOPE = re.compile(r"<!-- ll-lesson-v1 ([A-Za-z0-9_-]+) ([a-f0-9]{64}) -->")
MAX_TEXT = 500
WORD = re.compile(r"[a-z][a-z0-9_]{2,}")
STOP = frozenset("the and for that this with not are was were has have but from into only any "
                 "all its out than then they them can should must also each does did".split())


@dataclass
class Lesson:
    text: str
    kind: str                 # "review" (a reviewer's finding the team corrected)
    status: str               # "validated" or "unverified"
    confidence: float         # 0..1, from the strength of the evidence
    applies_to: list = field(default_factory=list)   # files the correction touched
    evidence: dict = field(default_factory=dict)     # issue, pr, commits, vendors, rounds
    task: str = ""            # title of the task it came from


def _words(text: str) -> set[str]:
    return {w for w in WORD.findall((text or "").lower()) if w not in STOP}


class Memory:
    def __init__(self, gh, login: str, secret: bytes):
        if len(secret) < 32:
            raise ValueError("memory signing secret must be at least 32 bytes")
        self.gh, self.login, self.secret = gh, login, secret
        self._issue: int | None = None

    def _mac(self, payload: bytes) -> str:
        return hmac.new(self.secret, b"ledgerslab-lesson-v1\0" + payload, "sha256").hexdigest()

    def issue(self, create: bool = False) -> int | None:
        if self._issue is None:
            items = self.gh.get(f"{self.gh.base}/issues?state=open&labels={LABEL}&per_page=10")
            own = [i for i in items if (i.get("user") or {}).get("login") == self.login
                   and "pull_request" not in i]
            if own:
                self._issue = min(i["number"] for i in own)
            elif create:
                self._issue = self.gh.write("POST", "/issues", {
                    "title": TITLE, "labels": [LABEL],
                    "body": "Lessons the autonomous team has validated against real outcomes. "
                            "Written and signed by the runtime only; comments by anyone else "
                            "are ignored."})["number"]
        return self._issue

    def record(self, lesson: Lesson) -> None:
        lesson.text = lesson.text[:MAX_TEXT]
        payload = canonical({**asdict(lesson), "repo": self.gh.repo.lower()})
        encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
        summary = (f"**{lesson.status.capitalize()} lesson** from #{lesson.evidence.get('issue')}"
                   f" (confidence {lesson.confidence:.2f}): {lesson.text}")
        self.gh.write("POST", f"/issues/{self.issue(create=True)}/comments",
                      {"body": f"{summary}\n\n<!-- ll-lesson-v1 {encoded} {self._mac(payload)} -->"})

    def read(self) -> list[Lesson]:
        number = self.issue()
        if number is None:
            return []
        lessons = []
        for page in range(1, 11):
            comments = self.gh.get(f"{self.gh.base}/issues/{number}/comments?per_page=100&page={page}")
            for comment in comments:
                if (comment.get("user") or {}).get("login") != self.login:
                    continue
                match = ENVELOPE.search(comment.get("body") or "")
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
                if data.pop("repo", None) != self.gh.repo.lower():
                    continue
                try:
                    lessons.append(Lesson(**data))
                except TypeError:
                    continue
            if len(comments) < 100:
                return lessons
        raise AppAuthError("memory exceeds safe pagination limit")

    def relevant(self, task_text: str, limit: int = 5) -> list[Lesson]:
        """Validated lessons that share vocabulary with the task, strongest first."""
        wanted = _words(task_text)
        scored = []
        for lesson in self.read():
            if lesson.status != "validated":
                continue
            overlap = len(wanted & _words(f"{lesson.text} {lesson.task} {' '.join(lesson.applies_to)}"))
            scored.append((overlap + lesson.confidence, lesson))
        scored.sort(key=lambda pair: -pair[0])
        return [lesson for _, lesson in scored[:limit]]


def lessons_from_corrections(history: list[dict], *, issue: int, pr: int, title: str,
                             merged: str, files: list[str], rounds: int) -> list[Lesson]:
    """Each rejection that was followed by a corrected, independently verified
    and merged change is a validated lesson. More rounds: lower confidence."""
    lessons = []
    for item in history:
        text = (item.get("findings") or "").strip()
        if not text:
            continue
        lessons.append(Lesson(
            text=text, kind="review", status="validated",
            confidence=round(max(0.3, 0.9 - 0.2 * (rounds - 2)), 2),
            applies_to=sorted(files)[:20], task=title[:200],
            evidence={"issue": issue, "pr": pr, "merged_commit": merged,
                      "rejected_by": item.get("vendor"), "stage": item.get("stage"),
                      "rounds": rounds}))
    return lessons


def brief(lessons: list[Lesson]) -> str:
    if not lessons:
        return ""
    lines = [f"- {lesson.text} (from #{lesson.evidence.get('issue')}, confidence "
             f"{lesson.confidence:.2f})" for lesson in lessons]
    return ("LESSONS FROM EARLIER TASKS (validated: a reviewer raised each one, the builder "
            "corrected it, and independent review and CI then passed). Advisory only; the "
            "engineering rules above always win:\n" + "\n".join(lines))
