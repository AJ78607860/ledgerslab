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


def decide(tmp_path, pr, labelled, slots="2", api_ok=True, timed=True, running=(), passed=0, raw=False,
           reserved=(), promotion=None, passed_runs=None):
    """A fake `gh` answers each call with what its --jq would print.

    ``labelled``: the open pull requests in the order they were given ci:go.
    ``running``: pull requests (open or closed) whose `tests` job is pending or running now.
    ``reserved``: runs whose slot check said go but whose suite GitHub hasn't listed yet.
    ``passed``: passing `tests` jobs from this workflow, for this pull request, head and base.
    ``passed_runs``: the run ids the completed-runs query returns (default: one per pass).
    ``promotion``: a pull request number that is the staging-to-main promotion."""
    gh = tmp_path / "gh"
    lines = ["#!/bin/bash", 'case "$*" in']
    if api_ok:
        lines.append(f'  *"/pulls/{pr} "*) echo b{"0" * 39} ;;')
        ids = passed_runs if passed_runs is not None else [700 + i for i in range(passed)]
        lines.append(f'  *"status=completed"*) printf "{"".join(f"{i}\\n" for i in ids)}" ;;')
        lines += [f'  *"/runs/{i}/jobs"*) echo {1 if i < 700 + passed else 0} ;;' for i in ids]
        promo = [promotion] if promotion else []
        others = [(900 + i, n) for i, n in enumerate(running)] + [(950 + i, n) for i, n in enumerate(reserved)]
        rows = "".join(f"{i} {n} {'staging main' if n in promo else 'x staging'}\\n" for i, n in others)
        lines.append(f'  *"status=in_progress"*) printf "{rows}1 {pr} x staging\\n" ;;')
        lines.append('  *"status=queued"*) printf "" ;;')
        lines += [f'  *"/runs/{900 + i}/jobs"*) echo "1 1 1" ;;' for i in range(len(running))]
        lines += [f'  *"/runs/{950 + i}/jobs"*) echo "0 1 0" ;;' for i in range(len(reserved))]
        for n in labelled:
            ref = "staging main o/r" if n == promotion else "x staging o/r"
            lines.append(f'  *"/pulls/{n} "*) echo "{ref}" ;;')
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
    for kwargs in ({"slots": "50"}, {"slots": "0"}, {"slots": "4"}, {"api_ok": False}, {"timed": False}):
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


# ---- QA round 1 on 5773b06 (R1-F1..F3)

def test_r1f1_one_slot_check_at_a_time_and_a_granted_slot_counts_before_its_suite_starts(tmp_path):
    flow = yaml_flow()
    assert flow["jobs"]["check"]["concurrency"] == {"group": "ci-slot-admission", "cancel-in-progress": False}
    # #20 was just given go; its suite isn't listed yet, so the only slot is taken.
    assert decide(tmp_path, 10, [10], "1", reserved=[20]) == (0, "go=false")   # #20 unlabelled since
    assert decide(tmp_path, 10, [10], "2", reserved=[20]) == (0, "go=true")


def test_r1f2_only_this_workflows_own_pass_for_this_head_and_base_is_reused(tmp_path):
    # a completed run whose suite did not pass (or was a waiting run) is not reuse
    code, out = decide(tmp_path, 10, [10], passed=0, passed_runs=[800], raw=True)
    assert "tested=false" in out and "go=true" in out
    code, out = decide(tmp_path, 10, [10], passed=1, raw=True)
    assert "tested=true" in out and "go=false" in out
    s = script()
    assert ".number == $PR and .base.sha == \\\"$base\\\"" in s and "event=pull_request&head_sha=$SHA" in s
    assert "check-runs" not in s                                   # a branch push's `tests` check never counts


def test_r1f3_the_promotion_never_takes_or_holds_a_slot(tmp_path):
    # labelled first, but it is the promotion: the ordinary pull request gets the only slot
    assert decide(tmp_path, 10, [5, 10], "1", promotion=5) == (0, "go=true")
    # its running suite does not count either
    assert decide(tmp_path, 10, [10], "1", running=[5], promotion=5) == (0, "go=true")


def test_three_slots_are_allowed():
    assert "1|2|3)" in script()


def yaml_flow():
    import yaml
    return yaml.safe_load(SLOT)
