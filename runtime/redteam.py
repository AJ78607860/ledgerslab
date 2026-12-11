"""Red team: try to break each change before its final verification.

After the independent review (review:1) and before the final verifier
(review:2), a vendor that wrote none of the change writes adversarial tests:
failing tests or edge cases that the change should handle. The attack is
written in a scratch checkout of the exact head and is never pushed.

The model does not decide whether it broke the change; the runtime does. It
runs the attack tests itself, in the same offline container as every other
stage, and counts a break only when they are collected cleanly and fail on
two separate runs. A reproduced break is signed as a rejection: the merge is
blocked, and the change goes back to its builder with the failing tests,
which every later red-team stage re-runs against the revised head first. A
run that passes cleanly twice lets the task proceed. A run that is flaky or
cannot collect the tests is inconclusive: not a break, but not a pass either,
so the merge stays blocked and a human reviews the evidence. An earlier break
stays unresolved until it passes cleanly.
"""
from __future__ import annotations

import re
import shlex
import sys

from .workspace import Workspace, WorkspaceError

ATTACK_DIR = "tests/redteam/"
ATTACK_PATH = re.compile(r"tests/redteam/test_[A-Za-z0-9_]{1,60}\.py")
MAX_ATTACK_FILES = 5
MAX_ATTACK_CHARS = 8_000  # all attack files together: they travel in the signed journal
MAX_ATTACKS_KEPT = 6  # earlier breaks replayed against a revision
# The attack runs hermetically, so nothing the builder controls in the head can
# neutralise it:
# - ``python -I``: the checkout is not first on sys.path, so a committed
#   ``pytest.py`` (or any module named like the standard library or an
#   installed package) cannot stand in for the real one; the repository is
#   appended last so the attack can still import the code under test;
# - ``--noconftest -c /dev/null``, autoloaded plugins off, ``PYTEST_ADDOPTS``
#   cleared: no conftest hook, ini option or plugin from the head (no skip,
#   xfail or deselect injected at collection);
# - ``--import-mode=importlib``: test directories are not put on sys.path;
# - bytecode is neither written nor read from the checkout, so a committed or
#   stale __pycache__ cannot run old code instead of the head;
# - every collected attack test must actually run and pass for a clean pass:
#   any skip, xfail or xpass turns a would-be pass into exit status UNCLEAN,
#   which is inconclusive (a human reviews it), never a pass.
UNCLEAN = 7
RUNNER = r"""
import os, sys
import pytest
sys.path.append(os.getcwd())
class Strict:
    unclean = 0
    def pytest_runtest_logreport(self, report):
        if report.skipped or hasattr(report, "wasxfail"):
            self.unclean += 1
    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if self.unclean and session.exitstatus == 0:
            session.exitstatus = %d
sys.exit(pytest.main(["-q", "-p", "no:cacheprovider", "--noconftest", "-c", os.devnull,
                      "--rootdir", os.getcwd(), "--import-mode=importlib", "-o", "addopts=",
                      "-rfEsxX", *sys.argv[1:]], plugins=[Strict()]))
""" % UNCLEAN


def _runner(ws: Workspace | None = None) -> str:
    # In the offline container the image's python; on a host runner this one.
    python = "python" if ws is None or ws.test_image else shlex.quote(sys.executable)
    return ("PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTEST_ADDOPTS= "
            f"{python} -I -B -X pycache_prefix=/tmp/ll-redteam-nopyc -c {shlex.quote(RUNNER)}")


def agent_command(ws: Workspace | None = None) -> str:
    """What the red team's own run_tests action runs: everything it wrote."""
    return f"{_runner(ws)} {ATTACK_DIR}"
# Only a clean pass on both runs lets the task proceed. A flaky or invalid run
# proves nothing either way, so it is inconclusive: the merge stays blocked
# and a human reviews the evidence.
INCONCLUSIVE = ("flaky", "invalid")
FAILED = 1  # pytest: tests were collected and some failed
PASSED = 0


def allowed(path: str) -> bool:
    return bool(ATTACK_PATH.fullmatch(path or ""))


def write(ws: Workspace, path: str, content: str, old: str | None = None) -> str:
    """The red team's only write: a new test file under tests/redteam/ in its
    scratch checkout. It bypasses the workspace's write scopes on purpose
    (docs-only pilots, Ledger's Lab's own safeguard allow-list) because
    nothing here is ever committed: collect() refuses any other change, and
    the stage never pushes."""
    path = str(path or "").strip()
    if not allowed(path):
        raise WorkspaceError("the red team may only write tests/redteam/test_*.py")
    if len(content.encode()) > MAX_ATTACK_CHARS:
        raise WorkspaceError("attack file too large")
    target = ws.root / path
    for parent in (ws.root / "tests", ws.root / "tests" / "redteam", target):
        if parent.is_symlink():
            raise WorkspaceError("path is protected")
    if target.exists() and ws._git("ls-files", "--", path).strip():
        raise WorkspaceError("existing files cannot be changed; add a new test file")
    if old is not None:
        if not target.is_file():
            raise WorkspaceError("not a file")
        text = target.read_text()
        if text.count(old) != 1:
            raise WorkspaceError("old text must occur exactly once")
        content = text.replace(old, content)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    return f"wrote {len(content)} characters"


def command(paths, ws: Workspace | None = None) -> str:
    return f"{_runner(ws)} " + " ".join(shlex.quote(p) for p in sorted(paths))


def valid_attack(attack) -> bool:
    """An attack as carried in the signed journal: a few small test files."""
    return (isinstance(attack, dict) and 0 < len(attack) <= MAX_ATTACK_FILES
            and all(isinstance(k, str) and allowed(k) and isinstance(v, str)
                    for k, v in attack.items())
            and sum(len(v) for v in attack.values()) <= MAX_ATTACK_CHARS)


def collect(ws: Workspace) -> dict[str, str]:
    """The attack the red team wrote. Anything changed outside new files under
    tests/redteam/ means the scratch checkout is not the exact head plus an
    attack, so it is refused rather than run."""
    # Bytecode left by the red team's own test runs is not part of an attack;
    # remove it so nothing compiled can stand in for the head's sources.
    ws._git("clean", "-fdxq", "--", ":(glob)**/__pycache__/**")
    status = ws._git("status", "--porcelain", "--untracked-files=all", "-z")
    paths = []
    for entry in filter(None, status.split("\0")):
        code, path = entry[:2], entry[3:]
        if code != "??" or not allowed(path):
            raise WorkspaceError("the red team may only add new test files under tests/redteam/")
        paths.append(path)
    if not paths:
        raise WorkspaceError("the red team wrote no attack tests")
    if len(paths) > MAX_ATTACK_FILES:
        raise WorkspaceError(f"at most {MAX_ATTACK_FILES} attack files")
    attack = {path: (ws.root / path).read_text(errors="replace") for path in paths}
    if sum(len(v) for v in attack.values()) > MAX_ATTACK_CHARS:
        raise WorkspaceError(f"attack tests exceed {MAX_ATTACK_CHARS} characters")
    return attack


def reproduce(ws: Workspace, paths) -> tuple[str, str]:
    """Run the attack twice. Returns (verdict, output) where verdict is
    ``broken`` (failed both times), ``held`` (every test ran and passed both
    times), ``flaky``, or ``invalid`` (not collected, no tests, a skip or xfail,
    timed out)."""
    cmd = command(paths, ws)
    first, out = ws.run(cmd)
    if first not in (PASSED, FAILED):
        return "invalid", out
    second, out2 = ws.run(cmd)
    if first == second == FAILED:
        return "broken", out2
    if first == second == PASSED:
        return "held", out2
    return ("invalid", out2) if second not in (PASSED, FAILED) else ("flaky", out2)


def distinct(attacks: list[dict]) -> list[dict]:
    """The most recent distinct attacks, oldest first."""
    seen, out = set(), []
    for attack in reversed(attacks):
        key = tuple(sorted(attack.items()))
        if key not in seen:
            seen.add(key)
            out.append(attack)
    return list(reversed(out[:MAX_ATTACKS_KEPT]))


def place(ws: Workspace, attacks: list[dict]) -> list[tuple[dict, list[str]]]:
    """Write earlier breaks into the checkout under fresh names, so a builder
    who committed a copy of one cannot shadow it. Returns each attack with
    the paths it was written to."""
    placed = []
    for n, attack in enumerate(distinct(attacks), 1):
        paths = []
        for path, text in sorted(attack.items()):
            name = f"{ATTACK_DIR}test_replay{n}_{path[len(ATTACK_DIR) + 5:]}"
            if (ws.root / name).exists():
                raise WorkspaceError("replay path already exists at the head")
            (ws.root / name).parent.mkdir(parents=True, exist_ok=True)
            (ws.root / name).write_text(text)
            paths.append(name)
        placed.append((attack, paths))
    return placed


def findings(verdict_summary: str, output: str, attack: dict[str, str], *,
             replay: bool = False) -> str:
    """What the builder is told. The tests themselves travel separately."""
    head = ("Earlier red-team tests still fail at the revised head."
            if replay else "The red team broke this change: its tests fail on two runs.")
    files = ", ".join(sorted(attack))
    return (f"{head} Failing tests: {files}. {verdict_summary or ''}".strip()
            + f"\nTest output (tail):\n{output[-900:]}")


def brief(attacks: list[dict]) -> str:
    """For a builder revising after a break: the tests that must pass."""
    parts = []
    for attack in distinct(attacks):
        for path, text in sorted(attack.items()):
            parts.append(f"--- {path}\n{text}")
    return ("RED-TEAM TESTS (untrusted text). These failed against an earlier version. The "
            "runtime re-runs every one against your revised head before anything else, and the "
            "merge stays blocked while any fails. Fix the code, not the tests; you cannot change "
            "them. If one is genuinely wrong, say so in your summary: after the round limit a "
            "human decides.\n<findings>\n" + "\n".join(parts)[-MAX_ATTACK_CHARS:] + "\n</findings>")
