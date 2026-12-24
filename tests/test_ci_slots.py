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


def decide(tmp_path, pr, labelled, slots="2", api_ok=True, timed=True, running=(), passed=0, raw=False):
    """``labelled``: the open pull requests in the order they were given ci:go.
    ``running``: pull requests (open or closed) whose `tests` job is running now.
    ``passed``: passing `tests` checks already on this head."""
    gh = tmp_path / "gh"
    lines = ["#!/bin/bash", 'case "$*" in']
    if api_ok:
        lines.append(f'  *"/check-runs"*) echo {passed} ;;')
        runs = "".join(f"{900 + i} {n}\\n" for i, n in enumerate(running)) + "1 " + str(pr) + "\\n"
        lines.append(f'  *"/workflows/ci.yml/runs"*) printf "{runs}" ;;')
        lines.append('  *"/runs/1/jobs"*) echo 1 ;;')
        lines.append('  *"/jobs"*) echo 1 ;;')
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
        "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "SHA": "a" * 40, "RUN": "1"})
    text = out.read_text()
    if raw:
        return done.returncode, text
    return done.returncode, "\n".join(x for x in text.split("\n") if x.startswith("go=")).strip()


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
    assert "github.event.label && (github.event.label.name != 'ci:go' ||" in CI
    assert "&& format('-{0}', github.run_id)" in CI


@pytest.mark.parametrize("pr,labelled,running,slots,go", [
    (10, [10], [20], "1", "false"),           # R2-F1: #20 was closed mid-suite; #10 waits for it
    (10, [10], [20, 30], "2", "false"),
    (10, [10, 11], [20], "2", "true"),        # one slot still free
    (10, [10], [], "1", "true")])
def test_r2f1_a_running_suite_holds_its_slot_after_its_label_or_pr_is_gone(tmp_path, pr, labelled, running, slots, go):
    assert decide(tmp_path, pr, labelled, slots, running=running) == (0, f"go={go}")


def test_r2f2_a_head_that_already_passed_is_not_tested_again(tmp_path):
    code, out = decide(tmp_path, 10, [10], passed=1, raw=True)
    assert code == 0 and "go=false" in out and "tested=true" in out


def test_r2f3_label_events_never_start_or_cancel_the_promotion():
    assert "github.event.label.name != 'ci:go' || (github.base_ref == 'main' && github.head_ref == 'staging')" in CI
    assert "!(github.base_ref == 'main' && github.head_ref == 'staging'" in SLOT
    assert "!github.event.label)" in CI


def test_r2f4_the_guide_says_a_slot_is_for_a_first_test_only():
    guide = (FLOWS.parents[1] / "docs" / "ci-slots.md").read_text(encoding="utf-8")
    assert "No slot, no first test." in guide
    assert "does not take away a check that already passed" in guide


def test_a_working_branch_push_wakes_qa_but_runs_no_suite():
    """Kept together: #248's push wake-up (R10-F1) and this PR's once per commit."""
    assert 'branches: ["**", "!checkpoint/**"]' in CI
    assert "(github.event_name == 'push' && (github.ref == 'refs/heads/main' || github.ref == 'refs/heads/staging'))" in CI
