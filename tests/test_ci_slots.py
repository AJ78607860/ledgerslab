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


def decide(tmp_path, pr, labelled, slots="2", api_ok=True):
    gh = tmp_path / "gh"
    gh.write_text("#!/bin/sh\n" + (f"printf '%s\\n' {' '.join(map(str, labelled))}\n" if api_ok else "exit 1\n"))
    gh.chmod(0o755)
    out = tmp_path / "out"
    out.write_text("")
    done = subprocess.run(["bash", "-c", script()], capture_output=True, text=True, env={
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "PR": str(pr), "SLOTS": slots, "GITHUB_REPOSITORY": "o/r",
        "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")})
    return done.returncode, out.read_text().strip()


@pytest.mark.parametrize("pr,labelled,slots,go", [
    (248, [248], "2", "true"), (249, [249, 248], "2", "true"), (250, [250, 249, 248], "2", "false"),
    (249, [249, 248], "1", "false"), (24, [248, 249], "2", "false"), (100, [100, 99, 9], "2", "false")])
def test_only_the_first_labelled_pull_requests_hold_a_slot(tmp_path, pr, labelled, slots, go):
    assert decide(tmp_path, pr, labelled, slots) == (0, f"go={go}")


def test_a_bad_limit_or_an_unreachable_github_never_grants_a_slot(tmp_path):
    for kwargs in ({"slots": "50"}, {"slots": "0"}, {"api_ok": False}):
        code, out = decide(tmp_path, 1, [1], **kwargs)
        assert code != 0 and "true" not in out


def test_a_waiting_run_never_uses_the_required_check_name():
    name = re.search(r"^    name: \$\{\{ \((.*)\) && 'tests' \|\| 'waiting for a CI slot' \}\}$", CI, re.M)
    cond = re.search(r"^    if: \$\{\{ !cancelled\(\) && \((.*)\) \}\}$", CI, re.M)
    assert name and cond and name[1] == cond[1]                  # named `tests` exactly when it runs
    assert not re.search(r"^  tests:", CI, re.M)                 # the fallback name is the job id


def test_other_labels_neither_start_nor_cancel_a_run():
    assert "types: [opened, synchronize, reopened, labeled]" in CI
    assert "github.event.action != 'labeled' || github.event.label.name == 'ci:go'" in SLOT
    assert "github.event.label.name != 'ci:go' && format('-{0}', github.run_id)" in CI
