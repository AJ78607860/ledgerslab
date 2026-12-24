"""Every rule of the RSI Bible has a test, or is openly listed as a gap.

Tests carry the rule they enforce as a marker, ``@pytest.mark.rule("...")``. This
file compares the markers, and every rule ID cited in code and tests, with the
Rules table of docs/quadrahelm-rsi-bible.md."""
import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIBLE = ROOT / "docs" / "quadrahelm-rsi-bible.md"
RULE_ID = re.compile(r"\b(?:QH|RSI)-[0-9]+\b")
CITED_IN = ("runtime", "tests", "agents", "bench", ".github")
CODE = {".py", ".js", ".json", ".md", ".yml", ".yaml", ".html", ".css", ".ini", ".txt"}

# Rules nothing in this repository enforces yet, each with the station issue
# that will cover it. Only ever shorten this list: a rule that gains a test must
# leave it, and the check below fails until it does.
NOT_YET = {
    "QH-1": 259,   # one pull request at a time: a working practice until the queue is clear
    "QH-4": 263,   # no model moves money: stated as policy, enforced by the policy registry
    "QH-7": 263,   # Caliber data stays in Caliber: needs the context resolver
    "QH-8": 266,   # screens are designed and approved first: the screen revamp
    "RSI-6": 265,  # versions are tagged; one-step rollback and revert PRs are phase 3
}


def bible_rules(text: str) -> set[str]:
    """The IDs in the first column of the Rules table."""
    section = re.search(r"^## Rules\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return set(re.findall(r"^\|\s*((?:QH|RSI)-[0-9]+)\s*\|", section.group(1), re.M)) if section else set()


def tagged(source: str) -> set[str]:
    """Rule IDs on ``test_*`` functions, read from the decorators themselves,
    so a comment or a helper cannot count as coverage."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                or not node.name.startswith("test_"):
            continue
        marks = [ast.unparse(d.func) for d in node.decorator_list if isinstance(d, ast.Call)]
        names = marks + [ast.unparse(d) for d in node.decorator_list]
        if any(n.startswith(("pytest.mark.skip", "pytest.mark.xfail")) for n in names):
            continue                                      # a test that may not run proves nothing
        for d in node.decorator_list:
            if isinstance(d, ast.Call) and ast.unparse(d.func) == "pytest.mark.rule":
                found |= {a.value for a in d.args if isinstance(a, ast.Constant)}
    return found


def problems(rules: set, covered: set, cited: set, gaps: dict) -> list[str]:
    return ([f"{r}: no test is tagged with it" for r in sorted(rules - covered - set(gaps))]
            + [f"{r}: has a test, so take it off the list" for r in sorted(covered & set(gaps))]
            + [f"{r}: cited or listed, but not in the Bible"
               for r in sorted((covered | cited | set(gaps)) - rules)]
            + [f"{r}: the list must name a station issue"
               for r, issue in sorted(gaps.items()) if issue not in range(258, 268)])


def repository() -> tuple[set, set]:
    covered, cited = set(), set()
    for folder in CITED_IN:
        for path in sorted((ROOT / folder).rglob("*")):
            if path.suffix in CODE and path.is_file() and "__pycache__" not in path.parts:
                text = path.read_text(encoding="utf-8", errors="replace")
                cited |= set(RULE_ID.findall(text))
                if folder == "tests" and path.name.startswith("test_") and path.suffix == ".py":
                    covered |= tagged(text)
    return covered, cited


def test_every_bible_rule_has_a_test_or_a_listed_gap():
    rules = bible_rules(BIBLE.read_text(encoding="utf-8"))
    assert len(rules) >= 15, "the Rules table could not be read"
    covered, cited = repository()
    assert problems(rules, covered, cited, NOT_YET) == []


def test_the_gap_list_is_honest():
    one, two = "QH-" + "1", "QH-" + "2"
    unknown = "QH-" + "99"
    assert problems({one, two}, {one}, set(), {two: 259}) == []
    assert "no test" in problems({one, two}, {one}, set(), {})[0]
    assert "take it off" in problems({one}, {one}, set(), {one: 259})[0]
    assert "not in the Bible" in problems({one}, {one}, {unknown}, {})[0]
    assert "not in the Bible" in problems({one}, {one, unknown}, set(), {})[0]
    assert "not in the Bible" in problems({one}, {one}, set(), {unknown: 259})[0]
    assert "station issue" in problems({one}, set(), set(), {one: 1})[0]


def test_only_a_marker_on_a_test_that_runs_counts():
    mark = '@pytest.mark.rule("X")\n'
    assert tagged(mark + "def test_a(): ...") == {"X"}
    assert tagged(mark + "def helper(): ...") == set()
    assert tagged("# " + mark + "def test_a(): ...") == set()
    assert tagged(mark + "@pytest.mark.skip\ndef test_a(): ...") == set()
    assert tagged(mark + '@pytest.mark.xfail(reason="")\ndef test_a(): ...') == set()


def test_only_the_rules_table_defines_a_rule():
    row = "| {} | text |\n"
    text = "Cites QH-" + "7.\n## Rules\n" + row.format("QH-" + "1") + "## Next\n" + row.format("QH-" + "2")
    assert bible_rules(text) == {"QH-" + "1"}
    assert bible_rules("no table") == set()
