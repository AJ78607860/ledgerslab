"""At most two pull requests are tested at a time, and an untested one can never look tested (docs/ci-slots.md)."""

import os
import re
import subprocess
from pathlib import Path

import pytest

FLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
CI = (FLOWS / "ci.yml").read_text(encoding="utf-8")
SLOT = (FLOWS / "ci-slot.yml").read_text(encoding="utf-8")
GO = (FLOWS / "ci-go.yml").read_text(encoding="utf-8")


BASE, MERGE = "b" + "0" * 39, "c" * 40
NOW = "e" * 40          # the pull request merged with the base as it is now


def script():
    body = SLOT.split("        run: |\n", 1)[1]
    return "\n".join(line[10:] for line in body.splitlines())


def decide(tmp_path, pr, labelled, slots="2", api_ok=True, timed=True, running=(), passed=0, raw=False,
           reserved=(), promotion=None, passed_runs=None, tested_against=None, lost=False, merge_now="e" * 40):
    """A fake `gh` answers each call with what its --jq would print.

    ``labelled``: the open pull requests in the order they were given ci:go.
    ``running``: pull requests (open or closed) whose `tests` job is pending or running now.
    ``reserved``: runs whose slot check said go but whose suite GitHub hasn't listed yet.
    ``passed``: passing `tests` jobs from this workflow, for this pull request, head and base.
    ``passed_runs``: the run ids the completed-runs query returns (default: one per pass).
    ``tested_against``: the base those passes were merged with (default: the base as it is now).
    ``lost``: GitHub no longer has the merge commit they tested.
    ``promotion``: a pull request number that is the staging-to-main promotion."""
    gh = tmp_path / "gh"
    lines = ["#!/bin/bash", 'case "$*" in']
    if api_ok:
        lines.append(f'  *"/pulls/{pr} --jq .base.ref"*) echo staging ;;')
        lines.append(f'  *"/pulls/{pr} --jq .merge_commit_sha"*) echo {merge_now} ;;')
        lines.append(f'  *"/commits/{NOW} "*) echo {BASE} {"a" * 40} ;;')
        lines.append(f'  *"/git/ref/heads/staging "*) echo {BASE} ;;')
        lines.append(f'  *"/commits/{MERGE} "*) ' + ("exit 1 ;;" if lost else f"echo {tested_against or BASE} ;;"))
        ids = passed_runs if passed_runs is not None else [700 + i for i in range(passed)]
        lines.append(f'  *"status=completed"*) printf "{"".join(f"{i}\\n" for i in ids)}" ;;')
        lines += [f'  *"/runs/{i}/jobs"*) echo {MERGE if i < 700 + passed else chr(34) * 2} ;;' for i in ids]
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
        "SHA": "a" * 40, "RUN": "1", "WAIT": "0"})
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
    assert not re.search(r"^  tests:", CI, re.M)                 # the fallback name is the job id


def test_no_label_event_starts_the_ci_workflow_so_none_hides_a_pass():
    # GitHub reads a required check from a workflow's newest run on a commit: on 33f6055 the QA bot's labels
    # started newer, skipped ci runs, and the passed `tests` check no longer counted.
    assert "    types: [opened, synchronize, reopened]\n" in CI and "labeled" not in CI.split("jobs:")[0]
    assert "    types: [labeled, unlabeled]\n" in GO and "'tests'" not in GO
    jobs = dict(re.findall(r"^  (slot|start|stop):\n(.*?)(?=^  \w+:\n|\Z)", GO.split("jobs:\n")[1], re.M | re.S))
    assert "if: github.event.action == 'labeled' && github.event.label.name == 'ci:go'" in jobs["slot"]
    assert "github.event.action == 'unlabeled' && github.event.label.name == 'ci:go'" in jobs["stop"]
    assert "needs: slot\n    if: needs.slot.outputs.go == 'true'" in jobs["start"]


def go_script(job):
    return "\n".join(x[10:] for x in GO.split(f"  {job}:\n")[1].split("        run: |\n")[1].split("\n\n")[0].splitlines())


@pytest.mark.parametrize("row,suite,started,code", [
    ("77 completed", 0, True, 0), ("77 in_progress", 1, False, 0),      # its suite is running already
    ("77 in_progress", 0, False, 1), ("0 none", 0, False, 1)])
def test_the_label_starts_the_pull_requests_own_finished_run_again(tmp_path, row, suite, started, code):
    gh = tmp_path / "gh"
    gh.write_text(f'''#!/bin/bash
case "$*" in
  *"-X POST"*) echo "$*" >> {tmp_path}/posts ;;
  *"/jobs?"*) echo {suite} ;;
  *) echo "{row}" ;;
esac
''')
    gh.chmod(0o755)
    done = subprocess.run(["bash", "-c", go_script("start")], capture_output=True, text=True, env={
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "PR": "10", "SHA": "a" * 40, "GITHUB_REPOSITORY": "o/r",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "WAIT": "0"})
    posts = tmp_path / "posts"
    assert done.returncode == code
    assert (posts.read_text().split()[-1] if posts.exists() else None) == (
        "repos/o/r/actions/runs/77/rerun" if started else None)


def test_a_run_started_again_reads_the_labels_and_the_merge_afresh(tmp_path):
    assert "'ci:go') || github.run_attempt > 1) &&" in SLOT
    assert decide(tmp_path, 10, [20])[1] == "go=false"                    # its label is gone
    assert f"merge={NOW}" in decide(tmp_path, 10, [10], raw=True)[1]
    assert "ref: ${{ needs.slot.outputs.merge || github.sha }}" in CI
    # a merge GitHub hasn't refreshed yet is never tested under the new base's name
    code, out = decide(tmp_path, 10, [10], raw=True, merge_now=MERGE)
    assert code == 0 and "go=true" in out and "merge=" not in out


def test_a_newer_run_for_a_passed_head_repeats_the_pass_without_testing(tmp_path):
    out = decide(tmp_path, 10, [10], passed=1, raw=True)[1]
    assert "tested=true" in out and f"merge={MERGE}" in out
    steps = CI.split("    steps:\n")[1]
    assert steps.count("      - ") == 1 + steps.count("        if: needs.slot.outputs.tested != 'true'\n")
    assert "needs.slot.outputs.go == 'true' || needs.slot.outputs.tested == 'true'" in CI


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
    assert "labeled" not in CI.split("jobs:")[0]
    assert "!(github.base_ref == 'main' && github.head_ref == 'staging'" in SLOT
    assert "!(github.base_ref == 'main' && github.head_ref == 'staging'" in GO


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
    assert "    concurrency:\n      group: ci-slot-admission\n      cancel-in-progress: false\n" in SLOT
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
    assert ".number == $PR" in s and "event=pull_request&head_sha=$SHA" in s
    assert "check-runs" not in s                                   # a branch push's `tests` check never counts


def test_r1f3_the_promotion_never_takes_or_holds_a_slot(tmp_path):
    # labelled first, but it is the promotion: the ordinary pull request gets the only slot
    assert decide(tmp_path, 10, [5, 10], "1", promotion=5) == (0, "go=true")
    # its running suite does not count either
    assert decide(tmp_path, 10, [10], "1", running=[5], promotion=5) == (0, "go=true")


def test_three_slots_are_allowed():
    assert "1|2|3)" in script()


def test_a_pass_from_before_the_base_branch_moved_is_not_reused(tmp_path):
    # GitHub's `base.sha` for a pull request does not move with the branch, so the tested merge decides.
    code, out = decide(tmp_path, 10, [10], passed=1, tested_against="d" * 40, raw=True)
    assert code == 0 and "tested=false" in out and "go=true" in out
    assert ".base.sha" not in script()


def test_a_pass_whose_merge_commit_is_gone_is_not_reused(tmp_path):
    code, out = decide(tmp_path, 10, [10], passed=1, lost=True, raw=True)
    assert code == 0 and "tested=false" in out and "go=true" in out


def test_the_suite_names_the_merge_it_tested():
    assert "- name: Tested merge ${{ needs.slot.outputs.merge || github.sha }}\n" in CI
    assert 'startswith("Tested merge ")' in script()
