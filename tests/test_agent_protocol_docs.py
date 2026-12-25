import inspect
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime import live_pilot
from runtime.caliber import BLOCKED_LABELS
from runtime.github_app import AppAuthError
from runtime.handover import task_digest
from runtime.store import MERGE_READY, READY, REVIEW1, REVIEW2
from runtime.workspace import Workspace

PROTOCOL = Path(__file__).resolve().parent.parent / "docs" / "agent-protocol.md"


def _text():
    return PROTOCOL.read_text(encoding="utf-8")


def test_new_work_and_existing_pr_work_require_linked_issue_with_acceptance_criteria():
    text = _text()
    assert "There is no implementation work without a linked issue that has acceptance criteria" in text
    assert "including in an existing pull request" in text
    assert "Before taking on implementation work in an existing pull request" in text
    assert "confirm that it is linked to an issue with acceptance criteria" in text


def test_claiming_pr_is_separate_coordination_step_and_issue_claim_is_authoritative():
    text = _text()
    assert "Claiming a pull request is a separate coordination step for existing work" in text
    assert "the linked issue claim is still the authoritative one" in text
    assert "another session may change the pull request only after a handover on the linked issue" in text


def test_governance_files_require_human_authored_reviewed_pr():
    text = _text()
    assert "a person authored the change and a person reviewed it" in text
    assert "if it changes a governance file such as `AGENTS.md`" in text
    assert (
        "human review of an autonomous agent's change is not a substitute "
        "for a human-authored, reviewed pull request" in text
    )


def test_administrator_settings_are_not_in_ask_aj_permission_list():
    text = _text()
    ask_section = _section(text, "## 5. What needs AJ", "## 6.").split("Ask AJ before you:\n", 1)[1]
    ask_section = ask_section.split("\n\nDo not change administrator settings", 1)[0]
    assert "settings" not in ask_section.lower()
    assert "rulesets" not in ask_section.lower()
    assert "secrets" not in ask_section.lower()


def test_sessions_describe_administrator_settings_changes_but_do_not_perform_them():
    text = _text()
    assert "Do not change administrator settings" in text
    assert "Describe the required change to AJ in a comment and let AJ make it" in text


def test_stop_and_hold_rechecked_immediately_before_every_manual_merge_including_promotion():
    text = _text()
    assert "Immediately before every manual merge, including AJ's promotion of `staging` to `main`" in text
    assert "run the whole stop-and-hold check again" in text


CHECKLIST = ("`LEDGERSLAB_STOP`", "the control issue", "`team:stop`", "`hold`", "`needs-aj`",
             "`needs-human`", "`design:needed`")


def _section(text, start, end):
    return text.split(start, 1)[1].split(end, 1)[0]


def test_r4f3_one_stop_and_hold_check_names_every_stop_control():
    """R4-F3/R4-F4: the checklist covers every control in collaborators.md."""
    check = _section(_text(), "### The stop-and-hold check", "## 2. While you build")
    for item in CHECKLIST:
        assert item in check, item
    assert "before every push and before every manual merge" in check
    assert "promotion of `staging` to `main` included" in check
    assert "whole repository" in check
    assert "If you cannot verify an item, treat it as a stop" in check


def test_r4f4_push_and_merge_both_require_the_whole_check():
    text = _text()
    build = _section(text, "## 2. While you build", "## 3.")
    assert "Check again just before every push" in build and "run the whole stop-and-hold check" in build
    merge = _section(text, "## 4. Review and merge", "## 5.")
    assert merge.count("whole stop-and-hold check") == 2      # staging merges and promotion


def test_r4f2_an_ordinary_claim_never_supersedes_a_stale_one():
    text = _text()
    assert "An ordinary claim never supersedes a stale claim" in text
    assert "only the first valid takeover naming it retires it and becomes the claim" in text


def test_an_open_pull_request_can_be_handed_over_when_a_session_stops():
    text = _text()
    handing_over = _section(text, "6. **Handing over.**", "### The stop-and-hold check")
    assert "`Handover: <random id> to <tool>/<topic>/<new random id>`" in handing_over
    assert "releases both the issue and its open pull request" in handing_over
    assert "`Takeover: retiring stale claim <random id>; Claim: <tool>/<topic>/<new random id>`" in handing_over
    assert "Claim withdrawn: a1" in handing_over and "Session `b2` then comments its own claim" in handing_over
    assert "hand over or withdraw your claim as in section 1, item 6" in _section(text, "## 6. When you stop", "## 7.")


def test_a_manual_staging_merge_needs_aj_asked_after_the_review_passed():
    merge = _section(_text(), "- **Merge into `staging`**", "- **Keep the number")
    assert "after that review passed on the exact head, you asked AJ to merge this pull request" in merge
    assert "A standing instruction does not replace asking" in merge


def test_a_named_handover_leaves_one_clear_owner():
    handing_over = _section(_text(), "6. **Handing over.**", "### The stop-and-hold check")
    assert "ends the old claim and makes the new one live at once" in handing_over
    assert "its claim goes stale three hours after the handover comment" in handing_over
    assert "`b2` still has the work" in handing_over and "`c3` withdraws" in handing_over
    assert "not withdrawn, handed over, stale or retired wins" in _text()


def test_only_a_named_renewal_on_the_issue_keeps_a_claim_live():
    renewing = _section(_text(), "**Renewing.**", "For example, session `a1`")
    assert "The three hours run from the comment that made the claim live" in renewing
    assert "`Claim active: <random id>`" in renewing
    assert "it counts only while the claim is still live" in renewing
    assert "Nothing else renews a claim" in renewing


def test_no_session_merges_to_main_even_with_permission():
    needs_aj = _section(_text(), "## 5. What needs AJ", "## 6.")
    assert "**Only AJ merges to `main` or releases to production.**" in needs_aj
    assert "AJ's permission never lets a session do it instead" in needs_aj
    assert "`main`" not in _section(needs_aj, "Ask AJ before you:", "Do not change")


def test_the_control_issue_is_named_with_what_counts_as_a_stop():
    check = _section(_text(), "### The stop-and-hold check", "## 2. While you build")
    assert "issues/23)" in check and "`LEDGERSLAB_CONTROL_ISSUE`" in check
    assert '`"master_stop": true` is a stop' in check and "A missing record is a stop too" in check


def _issue(**changes):
    return {"number": 14, "id": 140, "title": "A task", "body": "Do it.", "state": "open",
            "author_association": "OWNER", "user": {"id": 9, "type": "User"}, **changes}


APPROVED = task_digest("acme/app", _issue())
NOT_APPROVED = [{"state": "closed"}, {"body": "Do something else."}, {"title": "Another task"},
                {"author_association": "NONE"}, {"user": {"id": 10, "type": "User"}}]


class _GitHub:
    """Records every read and write of the automatic merge."""
    base, repo = "/repos/acme/app", "acme/app"

    def __init__(self, issue_labels=(), pr_labels=(), team_stop=False, issue=None):
        self.issue = issue or {}
        self.issue_labels, self.pr_labels, self.team_stop = issue_labels, pr_labels, team_stop
        self.reads, self.merged = [], False

    def get(self, path):
        self.reads.append(path.removeprefix(self.base))
        if "labels=team:stop" in path:
            return [{"number": 1}] if self.team_stop else []
        if path.endswith("/issues/14"):
            return _issue(labels=[{"name": n} for n in ("agent-task", "ready", *self.issue_labels)],
                          **self.issue)
        if path.endswith("/pulls/15"):
            return {"labels": [{"name": n} for n in self.pr_labels]}
        raise AssertionError(f"the merge gate now reads {path}: update docs/agent-protocol.md")

    def write(self, method, path, body=None):
        if (method, path) == ("PUT", "/pulls/15/merge"):
            self.merged = True
            raise _Merged


class _Merged(Exception):
    pass


def _merge(gh, stopped=False):
    runner = live_pilot.PilotRunner.__new__(live_pilot.PilotRunner)
    runner.gh, runner.digest, runner.author_ids = gh, APPROVED, {9}
    runner.store = SimpleNamespace(stopped=lambda *scopes: stopped)
    runner.merge_to_staging(SimpleNamespace(issue=14, title="A task", pr={"number": 15}), "a" * 40)


@pytest.mark.parametrize("held", [
    {"team_stop": True}, {"stopped": True}, *({"issue": change} for change in NOT_APPROVED),
    *({"issue_labels": (label,)} for label in sorted(BLOCKED_LABELS)),
    *({"pr_labels": (label,)} for label in sorted(BLOCKED_LABELS))])
def test_the_automatic_merge_is_refused_by_every_control_the_page_names(held):
    held = dict(held)
    stopped = held.pop("stopped", False)
    gh = _GitHub(**held)
    with pytest.raises(AppAuthError):
        _merge(gh, stopped)
    assert not gh.merged


class _Pushed(Exception):
    pass


class _Checkout(Workspace):
    """The real commit-and-push, with git itself replaced. `on_commit` runs
    after the stage's first check, so only the check before the push can see it."""

    def __init__(self, on_commit):
        self.governance, self.pilot_docs_only, self.on_commit = None, False, on_commit

    def _git(self, *args, **kwargs):
        if args[0] == "commit":
            self.on_commit()
        if args[0] == "push":
            raise _Pushed
        return "docs/page.md"


def _push(path, held):
    gh, state = _GitHub(), {"stopped": False, "lease": True}

    def on_commit():
        gh.reads.clear()
        for name, value in held.items():
            if name in state:
                state[name] = value
            else:
                setattr(gh, name, value)
    runner = live_pilot.PilotRunner.__new__(live_pilot.PilotRunner)
    runner.gh, runner.digest, runner.author_ids, runner.events = gh, APPROVED, {9}, []
    runner.store = SimpleNamespace(stopped=lambda *scopes: state["stopped"],
                                   owns_lease=lambda *a: state["lease"])
    task = SimpleNamespace(issue=14, title="A task", pr={"number": 15}, branch="agent/issue-14")
    job = SimpleNamespace(stage=READY, head_sha="", key="k", peer_id="p", fence=1)
    outcome = SimpleNamespace(status="finished", tests_passed=True)
    ws = _Checkout(on_commit)
    if path == "task branch":
        runner._publish(task, job, None, ws, outcome)
    else:
        runner._save_checkpoint(task, job, ws, outcome)
    return gh


PUSHES = ("task branch", "checkpoint")


@pytest.mark.parametrize("path", PUSHES)
@pytest.mark.parametrize("held", [
    {"team_stop": True}, {"stopped": True}, {"lease": False},
    *({"issue": change} for change in NOT_APPROVED),
    *({"issue_labels": (label,)} for label in sorted(BLOCKED_LABELS)),
    *({"pr_labels": (label,)} for label in sorted(BLOCKED_LABELS))])
def test_an_automatic_push_is_refused_by_every_control_the_page_names(path, held):
    with pytest.raises(AppAuthError, match="stopped, held or lease expired|ineligible|differ from the approved"):
        _push(path, held)


@pytest.mark.parametrize("path", PUSHES)
def test_an_automatic_push_goes_out_when_nothing_holds_it(monkeypatch, path):
    monkeypatch.setenv("LEDGERSLAB_STOP", "1")      # not read again here (#270)
    with pytest.raises(_Pushed):
        _push(path, {})


def test_the_page_names_exactly_what_the_automatic_merge_rechecks(monkeypatch):
    """If the gate starts to read LEDGERSLAB_STOP or the control issue (#270),
    this fails until the page says so."""
    gate = _section(_text(), "- **The autonomous factory merges its own tasks**", "- **Only AJ merges to `main`")
    named = re.search(r"for (`hold`.*?) on the task's issue or on its pull request", gate).group(1)
    assert set(re.findall(r"`([^`]+)`", named)) == BLOCKED_LABELS
    assert "`team:stop`" in gate and "It cannot cancel a merge that has already passed that check" in gate
    assert "It does not read `LEDGERSLAB_STOP` or the control issue again at that moment" in gate
    monkeypatch.setenv("LEDGERSLAB_STOP", "1")
    gh = _GitHub()
    with pytest.raises(_Merged):
        _merge(gh)
    assert gh.reads == ["/issues/14", "/issues?labels=team:stop&state=open&per_page=100", "/issues/14", "/pulls/15"]


def test_only_aj_clears_a_hold_and_being_asked_to_work_does_not():
    check = _section(_text(), "### The stop-and-hold check", "## 2. While you build")
    assert "Only AJ clears these" in check
    assert "A request to work on something doesn't lift a stop" in check
    assert "Don't prepare the change until it is cleared" in check
    assert "Never remove one unless AJ told you to, for this item" in check


def test_only_the_shared_account_can_claim_or_change_a_claim():
    eligible = _section(_text(), "5. **Read the comments again", "6. **Handing over.**")
    assert "Count only comments from the account the sessions share, AJ's (`AJ78607860`)" in eligible
    assert "claims, renewals, withdrawals, handovers, takeovers and resets" in eligible
    assert "ignore all of these from any other account" in eligible
    assert "It never approves anything" in eligible


def test_the_shared_account_never_proves_a_decision_by_aj():
    text = _text()
    needs_aj = _section(text, "## 5. What needs AJ", "## 6.")
    assert "a comment, review or label from that account doesn't show that AJ decided anything" in needs_aj
    assert "what AJ tells you directly in your own session" in needs_aj
    assert "or another session's word, ask AJ and wait" in needs_aj
    assert text.count("[what counts as AJ's decision](#5-what-needs-aj)") == 2      # holds and merges


def test_edited_claim_history_never_decides_who_has_the_work():
    edits = _section(_text(), "**Comments are never edited.**", "6. **Handing over.**")
    assert "An edited comment counts for nothing from the start" in edits
    assert "start the claims again on the same issue" in edits and "`Claims reset: <random id>`" in edits
    # Anyone can comment on a public issue: a stranger's reset must not end a live claim (#284, Grok).
    assert "A reset counts only from the shared account" in edits
    assert "Every claim before the newest one has ended" in edits
    assert "use that one instead of posting another" in edits
    assert "Start from the newest `Claims reset` from that account" in _text()


def test_the_first_issue_claim_also_wins_an_older_pull_request():
    winner = _section(_text(), "**The winner has the pull request too.**", "**Comments are never edited.**")
    assert "older than any claim on its issue: the first eligible claim on the issue wins it" in winner
    assert "reserves nothing" in winner


# Each check of the runtime's merge gate, and the words that describe it on the page.
MERGE_CHECKS = {
    "pr_open": "the pull request is open",
    "base_matches_project_branch": "into the right branch",
    "base_matches_caliber_branch": "into the right branch",
    "stage_merge_ready": "the runtime's record of the task has reached the merge-ready stage",
    "head_matches_verified_commit": "its head is exactly the commit that was verified",
    "three_independent_vendors": "three different vendors worked on it",
    "two_independent_ai_reviewers": "at least two that didn't build it reviewed it",
    "red_team_could_not_break_head": "the red team attacked that exact commit and could not break it",
    "repository_checks_green": "every repository check passed on that commit",
    "runtime_tests_passed_at_head": "the runtime's own test record",
    "mergeable": "GitHub can merge it",
    "stop_switch_clear": "no stop is on",
    "trunk_green": "`trunk:red`",
    "task_released": "the task is not held",
}


def test_the_page_describes_every_check_of_the_automatic_merge_gate():
    gate = _section(_text(), "- **The autonomous factory merges its own tasks**", "- **Only AJ merges to `main`")
    source = inspect.getsource(live_pilot.merge_gate) + inspect.getsource(live_pilot._gate)
    checks = _section(source, "checks = {", "return {")
    names = set(re.findall(r'^ +\(?"(\w+)"', checks, re.M)) | set(re.findall(r'else "(\w+)"\)', checks))
    names |= set(re.findall(r'gate\["checks"\]\["(\w+)"\] =', source))
    assert names == set(MERGE_CHECKS)
    for name, words in MERGE_CHECKS.items():
        assert words in gate, name
    assert "it changes none of the Tower files that run live" in gate


def test_a_late_withdrawal_leaves_only_a_takeover():
    handing_over = _section(_text(), "6. **Handing over.**", "### The stop-and-hold check")
    assert "The first two work only while the claim is live" in handing_over
    assert "Neither comment counts" in handing_over
    assert "the first session that posts a valid takeover naming `a1`" in handing_over


def test_the_list_for_aj_keeps_the_approvals_other_rules_ask_for():
    needs_aj = _section(_text(), "## 5. What needs AJ", "## 6.")
    assert "manual one-task pilot. Every run needs its own approval" in needs_aj
    assert "This list never replaces those" in needs_aj


def test_a_promotion_checks_every_change_it_carries():
    check = _section(_text(), "**What to check for labels.**", "## 2. While you build")
    assert "every pull request merged into `staging` since the last promotion" in check
    assert "every issue linked to those" in check
    assert "stays blocked while any item is unverified" in check
    assert "a decision to go ahead without the missing evidence doesn't clear it" in check
    for item in ("A commit with no pull request", "A pull request with no linked issue", "A label that can't be read"):
        assert f"| {item} |" in check, item


def test_the_stage_labels_mean_the_same_as_in_the_qa_guide():
    row = re.compile(r"^\| `(review:1|review:2|cto:final)` \| ([^|]+?) \|", re.M)
    guide = PROTOCOL.with_name("quadrahelm-qa.md").read_text(encoding="utf-8")
    ours = dict(row.findall(_text()))
    assert len(ours) == 3 and ours == dict(row.findall(guide))


SHA = "a" * 40
VENDORS = [("p1", "anthropic", READY), ("p2", "openai", REVIEW1), ("p3", "google", REVIEW2)]


def _gate_result(broken=None):
    """The real merge gate for one task that is ready to merge, with one prerequisite broken."""
    def run(name, conclusion="success"):
        return {"name": name, "status": "completed", "conclusion": conclusion, "app": {"slug": "github-actions"}}
    other = "b" * 40
    pr = {"state": "closed" if broken == "pr_open" else "open", "mergeable": broken != "mergeable",
          "base": {"ref": "main" if broken == "base_matches_project_branch" else "staging"},
          "head": {"sha": SHA}, "labels": [{"name": "hold"}] if broken == "task_released" else []}
    runs = [run("tests")] + ([run("lint", "failure")] if broken == "repository_checks_green" else [])
    touches = {"three_independent_vendors": VENDORS[:2],
               "two_independent_ai_reviewers": [*VENDORS[:2], ("p3", "google", READY)]}.get(broken, VENDORS)
    flag = {"stop_switch_clear": "team:stop", "trunk_green": "trunk:red"}.get(broken)

    def get(path):
        if "/check-runs" in path:
            return {"check_runs": runs}
        if "/issues?labels=" in path:
            return [{"number": 1}] if flag and f"labels={flag}&" in path else []
        return pr if path.endswith("/pulls/15") else _issue(labels=[{"name": "agent-task"}, {"name": "ready"}])
    task = SimpleNamespace(stage=REVIEW2 if broken == "stage_merge_ready" else MERGE_READY,
                           head_sha=other if broken == "head_matches_verified_commit" else SHA)
    store = SimpleNamespace(
        db=None, task=lambda key: task, touches=lambda key: touches, stopped=lambda *scopes: False,
        _ci_state=lambda db, sha: "missing" if broken == "runtime_tests_passed_at_head" else "success")
    handoff = SimpleNamespace(head=SHA, redteam_head=other if broken == "red_team_could_not_break_head" else SHA)
    return live_pilot._gate(SimpleNamespace(base="/repos/acme/app", get=get), store, "k",
                            SimpleNamespace(issue=14, pr={"number": 15}),
                            SimpleNamespace(base_branch="staging", checks={"tests"}), handoff)


def test_the_automatic_merge_gate_opens_when_every_prerequisite_holds():
    gate = _gate_result()
    assert gate["ready_for_human_approver"] is True
    assert set(gate["checks"]) == set(MERGE_CHECKS) - {"base_matches_caliber_branch"}


@pytest.mark.parametrize("name", sorted(set(MERGE_CHECKS) - {"base_matches_caliber_branch"}))
def test_each_prerequisite_on_the_page_keeps_the_automatic_merge_gate_shut(name):
    gate = _gate_result(broken=name)
    assert gate["ready_for_human_approver"] is False
    failed = {check for check, passed in gate["checks"].items() if not passed}
    # Two reviewers who didn't build it already make three vendors, so fewer vendors fail both.
    implied = {"two_independent_ai_reviewers"} if name == "three_independent_vendors" else set()
    assert failed == {name} | implied


def test_a_session_can_check_the_stop_variable_without_reading_settings():
    check = _section(_text(), "### The stop-and-hold check", "## 2. While you build")
    assert "the log of the newest finished job of the `ledgerslab` workflow" in check
    assert "Don't rely on a job that started more than two hours ago" in check
    assert "sessions check it either way" in check
    workflow = PROTOCOL.parent.parent / ".github" / "workflows" / "ledgerslab.yml"
    assert "LEDGERSLAB_STOP: ${{ vars.LEDGERSLAB_STOP }}" in workflow.read_text(encoding="utf-8")
