"""Stylesheet contracts for the dashboard's running and waiting task links."""

import re
from pathlib import Path


CSS = (Path(__file__).resolve().parents[1] / "runtime/tower_assets/jarvis.css").read_text()


def declarations(selector, source=CSS):
    match = re.search(r"(?m)^\s*" + re.escape(selector) + r"\s*\{([^{}]*)\}", source)
    assert match is not None, selector
    return dict(tuple(part.strip() for part in rule.split(":", 1))
                for rule in match[1].split(";") if rule.strip())


def row_breakpoint(width, selector):
    blocks = re.findall(r"@media \(max-width: " + str(width) + r"px\)\s*\{((?:[^{}]|\{[^{}]*\})*)\}", CSS)
    return next(block for block in blocks if selector + " {" in block)


def test_desktop_work_rows_give_long_titles_and_projects_wrapping_tracks():
    for selector in (".run-row", ".wait-row"):
        row = declarations(selector)
        assert row["display"] == "grid"
        assert "minmax(0," in row["grid-template-columns"]
        assert row["overflow-wrap"] == "anywhere"
    assert "fit-content(" in declarations(".run-row")["grid-template-columns"]
    assert "minmax(0, 1fr) fit-content(" in declarations(".wait-row")["grid-template-columns"]
    title = declarations(".wait-row b")
    assert title.get("white-space") != "nowrap"
    assert title.get("text-overflow") != "ellipsis"


def test_narrow_work_rows_move_status_below_title_and_allow_labels_to_wrap():
    run = row_breakpoint(1100, ".run-row")
    assert declarations(".run-row > .steps", run)["grid-column"] == "1 / -1"
    assert declarations(".run-row > .steps", run)["grid-row"] == "2"
    assert declarations(".steps")["flex-wrap"] == "wrap"
    assert declarations(".run-row .steps span")["white-space"] == "normal"

    wait = row_breakpoint(760, ".wait-row")
    assert declarations(".wait-row", wait)["grid-template-columns"] == "fit-content(20%) minmax(0, 1fr)"
    assert declarations(".wait-row > .muted, .wait-row > .pill", wait)["grid-column"] == "2"
    assert declarations(".wait-row .spacer")["display"] == "none"
    assert declarations(".wait-row .pill")["white-space"] == "normal"


def test_work_row_focus_keeps_the_shared_outline_inside_the_link():
    assert declarations(":focus-visible")["outline"] == "2px solid var(--purple)"
    focus = declarations(".run-row:focus-visible, .wait-row:focus-visible")
    assert focus == {"outline-offset": "-2px"}


def test_work_rows_do_not_clip_text_or_add_external_assets():
    for selector in (".run-row", ".wait-row", ".wait-row b"):
        row = declarations(selector)
        assert row.get("overflow") != "hidden"
        assert row.get("white-space") != "nowrap"
    rows = "\n".join(line for line in CSS.splitlines() if ".run-row" in line or ".wait-row" in line)
    assert "url(" not in rows and "@import" not in rows
