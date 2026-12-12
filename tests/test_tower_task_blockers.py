from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "runtime" / "tower_assets"


def _task_row_source():
    source = (ASSETS / "tower.js").read_text(encoding="utf-8")
    start = source.index("function taskRow(task)")
    return source[start:source.index("function renderTasks()", start)]


def test_task_row_shows_first_blocker_and_more_count():
    row = _task_row_source()
    assert "task.blockers" in row
    assert "blockers.length" in row
    assert "blockers[0]" in row
    assert "more" in row
    assert "issue-blockers" in row


def test_task_row_adds_nothing_without_blockers():
    row = _task_row_source()
    assert "if (blockers.length)" in row


def test_blocker_style_exists():
    css = (ASSETS / "tower.css").read_text(encoding="utf-8")
    assert ".issue-blockers" in css
