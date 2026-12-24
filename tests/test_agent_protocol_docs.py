from pathlib import Path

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
    assert "explicitly hand the work over on the linked issue" in text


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
    ask_section = text.split("## 5. What needs AJ\n\nAsk AJ before you:\n", 1)[1]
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


CHECKLIST = ("`LEDGERSLAB_STOP`", "the control issue", "`team:stop`", "`hold`", "`needs-aj`")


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

