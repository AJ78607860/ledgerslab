from pathlib import Path

DOC = Path(__file__).resolve().parent.parent / "docs" / "autonomous.md"
HEADING = "## Giving it a task"


def _section():
    text = DOC.read_text(encoding="utf-8")
    return text.split(HEADING + "\n", 1)[1].split("\n## ", 1)[0]


def test_giving_it_a_task_directly_follows_opening_paragraph():
    text = DOC.read_text(encoding="utf-8")
    first_heading = text.index("\n## ")
    assert text[first_heading + 1:].startswith(HEADING + "\n")


def test_giving_it_a_task_has_three_to_five_bullets_covering_the_labels():
    section = _section()
    bullets = [line for line in section.splitlines() if line.startswith("- ")]
    assert 3 <= len(bullets) <= 5
    for token in ("`agent-task`", "`ready`", "`priority`", "depends on #N", "`hold`"):
        assert token in section
