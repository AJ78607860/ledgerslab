"""At most two pull requests are tested at a time, and an untested one can never look tested (docs/ci-slots.md)."""

import os
import re
import subprocess
from pathlib import Path

import pytest

FLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
CI = (FLOWS / "ci.yml").read_text(encoding="utf-8")
SLOT = (FLOWS / "ci-slot.yml").read_text(encoding="utf-8")


def script():
    body = SLOT.split("        run: |\n", 1)[1]
    return "\n".join(line[10:] for line in body.splitlines())


def decide(tmp_path, pr, labelled, slots="2", api_ok=True, timed=True):
    """``labelled``: the open pull requests in the order they were given ci:go."""
    gh = tmp_path / "gh"
    lines = ["#!/bin/bash", 'case "$*" in']
    for i, n in enumerate(labelled):
        # labelled twice: only the latest time counts
        when = f"2026-12-01T00:00:00Z\\n2026-12-24T10:{i // 60:02d}:{i % 60:02d}Z\\n" if timed else ""
        lines.append(f'  *"/issues/{n}/events"*) printf "{when}" ;;')
    listed = " ".join(map(str, sorted(labelled, reverse=True)))
    lines += [f"  *) printf '%s\\n' {listed} ;;" if api_ok else "  *) exit 1 ;;", "esac"]
    gh.write_text("\n".join(lines) + "\n")
    gh.chmod(0o755)
    out = tmp_path / "out"
    out.write_text("")
    done = subprocess.run(["bash", "-c", script()], capture_output=True, text=True, env={
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "PR": str(pr), "SLOTS": slots, "GITHUB_REPOSITORY": "o/r",
        "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")})
    return done.returncode, out.read_text().strip()


@pytest.mark.parametrize("pr,labelled,slots,go", [
    (248, [248], "2", "true"), (249, [248, 249], "2", "true"), (250, [248, 249, 250], "2", "false"),
    (249, [248, 249], "1", "false"), (24, [248, 249], "2", "false"), (300, list(range(1, 301)), "2", "false"),
    # an older pull request labelled later waits; the running one keeps its slot
    (10, [20, 10], "1", "false"), (20, [20, 10], "1", "true")])
def test_the_first_ones_labelled_hold_the_slots(tmp_path, pr, labelled, slots, go):
    assert decide(tmp_path, pr, labelled, slots) == (0, f"go={go}")


def test_a_bad_limit_or_an_unreachable_github_never_grants_a_slot(tmp_path):
    for kwargs in ({"slots": "50"}, {"slots": "0"}, {"api_ok": False}, {"timed": False}):
        code, out = decide(tmp_path, 1, [1], **kwargs)
        assert code != 0 and "true" not in out


def test_a_waiting_run_never_uses_the_required_check_name():
    name = re.search(r"^    name: \$\{\{ \((.*)\) && 'tests' \|\| 'waiting for a CI slot' \}\}$", CI, re.M)
    cond = re.search(r"^    if: \$\{\{ !cancelled\(\) && \((.*)\) \}\}$", CI, re.M)
    assert name and cond and name[1] == cond[1]                  # named `tests` exactly when it runs
    assert "github.base_ref == 'main' && github.head_ref == 'staging'" in cond[1]   # only a promotion skips the slot
    assert "!github.event.label)" in cond[1]                        # and a label never retests it
    assert not re.search(r"^  tests:", CI, re.M)                 # the fallback name is the job id


def test_other_labels_neither_start_nor_cancel_a_run():
    assert "types: [opened, synchronize, reopened, labeled, unlabeled]" in CI
    assert "!github.event.label || github.event.label.name == 'ci:go'" in SLOT
    assert "github.event.label && github.event.label.name != 'ci:go' && format('-{0}', github.run_id)" in CI
