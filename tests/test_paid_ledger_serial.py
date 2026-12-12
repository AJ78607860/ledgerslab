"""Paid jobs that share the usage-ledger cache never run at the same time:
two overlapping runs would each restore the same spend snapshot and could
each reserve the remaining budget (QA on PR 32). Plain-text parsing, so the
test needs no YAML library."""
import re
from pathlib import Path

FLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
GROUP = "caliber-paid-ledger"


def _jobs(text: str) -> dict[str, str]:
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):\s*$", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def _header(text: str) -> str:
    return text.split("\njobs:\n", 1)[0]


def _group(block: str) -> tuple[str | None, str | None]:
    m = re.search(r"^\s*concurrency:\s*\n\s+group:\s*(\S+)\s*\n\s+cancel-in-progress:\s*(\S+)",
                  block, re.M)
    return (m.group(1), m.group(2)) if m else (None, None)


def _paid_ledger_jobs():
    for path in sorted(FLOWS.glob("*.yml")):
        text = path.read_text()
        if "\njobs:\n" not in text:
            continue
        for name, block in _jobs(text).items():
            if "LEDGERSLAB_PAID_CALLS: enabled" in block and re.search(
                    r"restore-keys:\s*ledger-\s*$", block, re.M):
                group, cancel = _group(block)
                if group is None:
                    group, cancel = _group(_header(text))
                yield path.name, name, group, cancel


def test_paid_jobs_sharing_the_ledger_cache_share_one_concurrency_group():
    jobs = list(_paid_ledger_jobs())
    assert {("caliber-agent.yml", "advance"), ("caliber-readonly.yml", "paid")} <= {
        (f, j) for f, j, _, _ in jobs}
    for flow, job, group, cancel in jobs:
        assert group == GROUP, f"{flow}:{job} restores the shared ledger under group {group}"
        assert cancel == "false", f"{flow}:{job} may cancel a paid run in progress"
