"""The scout: a free look at a task before any money is spent (#103, step 1).

Before the first build of a task, the scout reads the issue (no model call,
no cost) and answers two questions:

1. **Can the agents do it at all?** If the issue asks for changes to files
   agents may not edit (``runtime/workspace.py``'s safeguards), every builder
   will fail, as #55 and #59 did. The task pauses for a person instead.
2. **How big is it?** A rough size from the files and checks it names, so a
   large task can be split before it burns several builders' budgets.

The scout is deliberately conservative: a path mentioned in a sentence that
says not to change it ("do not change", "without editing", "outside") is not
counted, and a maintainer can skip the scout with the ``scout:skip`` label.
"""
from __future__ import annotations

import re

from .workspace import GOVERNANCE_FILES, is_safeguard

SKIP_LABEL = "scout:skip"
# Root files a bare name can only mean (judged by the workspace safeguards like any path).
ROOT_FILES = frozenset({"pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.cfg",
                        "setup.py", "package.json", "package-lock.json", "render.yaml",
                        "Dockerfile", "Makefile", "LICENSE", "README.md"})
MARKER = "<!-- ll-scout -->"
_PATH = re.compile(r"`((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,6}|(?:[A-Za-z0-9_.-]+/)*(?:Dockerfile|Makefile|LICENSE))`")
_NEGATED = re.compile(r"\b(do not|don't|never|without|outside|not allowed|must not|cannot|can't|"
                      r"no changes? to|leave .{0,40} unchanged|read[- ]only)\b", re.I)
_CHECK = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+\S", re.M)


_EDIT = re.compile(r"\b(change|changes|edit|modify|update|add|fix|rewrite|remove|delete|create|"
                   r"refactor|rename|move|replace|implement|write|extend|bump|upgrade|downgrade|install|configure)\b", re.I)
_LIST = re.compile(r"\s*(?:(?:and|or)\s+)?(?:`[^`]+`\s*(?:(?:and|or)\s+)?)+[.!?]?\s*", re.I)
_NOT_BEFORE = re.compile(r"\bnot\s*$|\bexcept\s*$|\bbut not\s*$", re.I)


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text or "") if s.strip()]


def _paths(sentence: str) -> list[str]:
    """Backticked repository paths in a sentence, skipping one introduced by
    "not"/"except" ("Edit `a.py` (not `b.md`)"), with a leading ./ removed."""
    out = []
    for m in _PATH.finditer(sentence):
        if _NOT_BEFORE.search(sentence[max(0, m.start() - 12):m.start()].rstrip("(` ")):
            continue
        path = m.group(1)
        path = path[2:] if path.startswith("./") else path
        if ".." in path or path.startswith("/"):
            continue
        out.append(path)
    return out


def named_files(body: str) -> list[str]:
    """Every repository path the issue names outside a "leave it alone"
    sentence, in order of first mention (used for the size estimate)."""
    found: list[str] = []
    for sentence in _sentences(body):
        if _NEGATED.search(sentence):
            continue
        for path in _paths(sentence):
            if path not in found:
                found.append(path)
    return found


def files_to_change(body: str) -> list[str]:
    """Paths the issue asks to change: named in a sentence with an editing
    verb ("change", "edit", "add", "fix"…) and no "leave it alone" wording.
    A path that is only read or mentioned ("Read `x`", "`y` still passes")
    is not counted. Bare names are counted only for the root governance
    files, which can be judged without a folder."""
    found: list[str] = []
    for sentence in _sentences(body):
        if _NEGATED.search(sentence):
            continue
        # Judge each clause on its own: "Read `a`, then edit `b`" asks to change b only.
        # Judge each clause on its own ("Read `a`, add `b`" asks to change b only).
        # A clause that is nothing but a list of paths continues the clause before
        # it: "Change `a`, `b`" and "Files to change: `a`, `b`" both mean a and b.
        editing = False
        for clause in re.split(r"[,;:]\s*|\s+(?:then|and then|after that)\s+", sentence):
            if _LIST.fullmatch(clause):
                if not editing:
                    continue
            else:
                editing = bool(_EDIT.search(clause))
                if not editing:
                    continue
            for path in _paths(clause):
                if ("/" in path or path in GOVERNANCE_FILES or path in ROOT_FILES) and path not in found:
                    found.append(path)
    return found


def size(body: str, files: list[str]) -> str:
    """small, medium or large, from the files and checks the issue names."""
    checks = len(_CHECK.findall(body or ""))
    score = len(files) * 2 + checks + len(body or "") // 1500
    return "small" if score <= 6 else "medium" if score <= 14 else "large"


def scout(body: str, labels=()) -> dict:
    """The scout's verdict on an issue: ``ok``, the protected files that
    block it, its size, and the files it names."""
    if SKIP_LABEL in set(labels or ()):
        return {"ok": True, "skipped": True, "blocked_by": [], "size": None, "files": []}
    files = files_to_change(body)
    blocked = [f for f in files if is_safeguard(f)]
    return {"ok": not blocked, "skipped": False, "blocked_by": blocked,
            "size": size(body, named_files(body)), "files": files}


def marker(body: str) -> str:
    """The scout's comment marker for this wording of the issue: a reworded
    issue gets a fresh verdict, the same wording never gets a second one."""
    import hashlib
    return f"<!-- ll-scout:{hashlib.sha256((body or '').encode()).hexdigest()[:12]} -->"


def report(verdict: dict, body: str = "") -> str:
    """The issue comment the scout leaves (once) before the first build."""
    if verdict["blocked_by"]:
        return (f"{MARKER}{marker(body)}\n**Scout: paused before any spend.** This task asks for changes to "
                f"{', '.join('`' + f + '`' for f in verdict['blocked_by'][:5])}, which the agents "
                "may not edit, so every builder would fail (the lesson of #55 and #59). A "
                "maintainer can make that change first in a human-reviewed PR, or reword the "
                "issue (editing it restarts the task). Removing `needs-human` alone pauses it again. "
                f"If the scout misread the issue, add the `{SKIP_LABEL}` label (it skips only this free "
                "check: the agents still cannot edit protected files).")
    advice = (" It is large: consider splitting it into smaller issues so each fits one builder."
              if verdict["size"] == "large" else "")
    named = f" It names {len(verdict['files'])} file(s)." if verdict["files"] else ""
    return (f"{MARKER}{marker(body)}\n**Scout:** no protected files in the way; estimated size "
            f"**{verdict['size']}**.{named}{advice}")
