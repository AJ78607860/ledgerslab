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
    assert "recheck that no `team:stop`, `hold` or `needs-aj` applies" in text
