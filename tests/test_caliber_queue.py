"""Caliber queue mode: discovery, dependencies, claims, template PR bodies and
hand-off in the repository's own flow. Synthetic data only."""
import json

import pytest

from runtime.caliber import (Conventions, TaskRef, dependencies, discover_tasks, handoff,
                             pr_body)
from runtime.github_app import AppAuthError, WriteClient

TRUSTED = {218475713}


class FakeRepo:
    def __init__(self, issues=(), pulls=None, labels_on=None):
        self.base = "/repos/synthetic-co/books"
        self.issues = {i["number"]: i for i in issues}
        self.pulls = pulls or {}
        self.labels_on = labels_on or {}
        self.writes = []

    def get(self, path):
        rel = path[len(self.base):]
        if rel.startswith("/issues?labels=team:stop"):
            return [i for i in self.issues.values()
                    if "team:stop" in {lbl["name"] for lbl in i["labels"]}]
        if rel.startswith("/issues?labels=agent-task"):
            page = int(rel.split("page=")[-1]) if "&page=" in rel else 1
            found = [i for i in self.issues.values()
                     if "agent-task" in {lbl["name"] for lbl in i["labels"]}]
            return found[(page - 1) * 100: page * 100]
        if rel.startswith("/issues/"):
            n = int(rel.split("/")[2])
            if n in self.pulls:
                return {"number": n, "pull_request": {},
                        "labels": [{"name": x} for x in self.labels_on.get(n, [])]}
            return self.issues[n]
        if rel.startswith("/pulls/"):
            return self.pulls[int(rel.split("/")[2])]
        raise AssertionError(rel)

    def write(self, method, rel, body):
        self.writes.append((method, rel, body))
        return {}


def issue(n, labels=("agent-task", "ready"), body="", author=218475713, state="open",
          reason=None):
    return {"number": n, "labels": [{"name": x} for x in labels], "body": body,
            "user": {"id": author}, "state": state, "state_reason": reason, "title": f"T{n}"}


def test_dependencies_read_only_depends_on_lines():
    body = ("**Depends on:** the stack #225 → #230. Don't claim this until #230 merges.\n"
            "See also #999.\nDepends also on #249 and #250.")
    assert dependencies(body) == [225, 230, 249, 250]


def test_discovery_respects_claims_holds_authors_and_dependencies():
    repo = FakeRepo(
        issues=[issue(1), issue(2, ("agent-task", "ready", "working:peer-a")),
                issue(3, ("agent-task", "ready", "building")),
                issue(4, ("agent-task", "ready", "building", "working:ledgerslab")),
                issue(5, ("agent-task", "ready", "needs-aj")), issue(6, author=1),
                issue(7, body="Depends on #100"), issue(8, body="Depends on #101"),
                issue(9, ("agent-task",)), issue(101, (), state="closed", reason="completed")],
        pulls={100: {"merged_at": None}})
    q = discover_tasks(repo, TRUSTED, Conventions())
    assert q["tasks"] == [1, 4, 8]
    assert q["skipped"] == {2: "claimed by another peer", 3: "claimed by another peer",
                            5: "not ready or held", 6: "author not trusted",
                            7: "waiting for #100", 9: "not ready or held"}
    repo.pulls[100]["merged_at"] = "2026-12-11T00:00:00Z"
    assert 7 in discover_tasks(repo, TRUSTED, Conventions())["tasks"]


def test_discovery_reads_every_page_of_agent_tasks():
    repo = FakeRepo([issue(n) for n in range(1, 151)])
    assert discover_tasks(repo, TRUSTED, Conventions())["tasks"] == list(range(1, 151))


def test_parallel_slots_are_refused_until_spend_is_shared():
    from pathlib import Path
    flow = Path(__file__).resolve().parents[1] / ".github/workflows/caliber-agent.yml"
    text = flow.read_text()
    assert "matrix" not in text and "agent --slots 1" in text


def test_stop_switch_empties_the_queue():
    repo = FakeRepo(issues=[issue(1), issue(2, ("team:stop",))])
    assert discover_tasks(repo, TRUSTED, Conventions()) == {"stopped": True, "tasks": [],
                                                            "skipped": {}}


TEMPLATE = """<!-- hint -->
## What this changes
<!-- what -->
## Rule book IDs
<!-- ids -->
## Vision Bible sections
## Tests
"""


def test_pr_body_follows_the_repository_template():
    task = TaskRef(7, "T", "## Goal\nDo X\n## Rule book IDs\nG9, AGT-GEN-2\n"
                   "## Vision Bible sections\n§7\n", "agent/issue-7", None)
    body = pr_body(task, TEMPLATE, "Added X <!-- sneaky -->")
    assert body.startswith("## What this changes\n\nCloses #7.\n\nAdded X &lt;!-- sneaky --&gt;")
    assert "## Rule book IDs\n\nG9, AGT-GEN-2" in body
    assert "## Vision Bible sections\n\n§7" in body
    assert "## Tests\n\n(not stated in the task)" in body
    assert "<!--" not in body
    assert pr_body(task, None, "s").startswith("Closes #7.")


def test_handoff_labels_final_stage_and_releases_only_our_claim():
    repo = FakeRepo(pulls={9: {}}, labels_on={9: ["working:ledgerslab"]})
    task = TaskRef(7, "T", "", "agent/issue-7", {"number": 9})
    handoff(repo, task, Conventions())
    kinds = [(m, r) for m, r, _ in repo.writes]
    assert kinds == [("POST", "/issues/9/comments"), ("POST", "/issues/9/labels"),
                     ("DELETE", "/issues/9/labels/working%3Aledgerslab")]
    assert repo.writes[1][2] == {"labels": ["cto:final"]}
    assert repo.writes[0][2]["body"].startswith("**ledgerslab, step: finish check**")
    repo.writes.clear()
    repo.labels_on[9] = ["working:ledgerslab"]
    handoff(repo, task, Conventions(human_gate=("needs-aj",)))
    assert repo.writes[1][2] == {"labels": ["cto:final", "needs-aj"]}
    assert "held by `needs-aj`" in repo.writes[0][2]["body"]
    repo.writes.clear()
    repo.labels_on[9] = ["cto:final"]
    handoff(repo, task, Conventions())
    assert repo.writes == []


def test_write_client_may_delete_only_its_own_claim_label():
    sent = []

    def transport(method, url, headers, body, timeout):
        sent.append((method, url))
        return 200, b"{}"
    gh = WriteClient("ghs_x", {}, transport, "synthetic-co/books")
    gh.write("DELETE", "/issues/9/labels/working%3Aledgerslab", {})
    for rel in ("/issues/9/labels/working%3Apeer-a", "/issues/9/labels/hold",
                "/issues/9/labels"):
        with pytest.raises(AppAuthError, match="not allowed"):
            gh.write("DELETE", rel, {})
    assert len(sent) == 1
    assert json.dumps(sent)  # nothing else was sent


def test_caliber_runs_hand_off_behind_aj_approval():
    # AJ, 11 Dec 2026: nothing Ledger's Lab builds for Caliber merges until AJ approves.
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "runtime/__main__.py").read_text()
    assert 'Conventions(template=template, human_gate=("needs-aj",))' in src
