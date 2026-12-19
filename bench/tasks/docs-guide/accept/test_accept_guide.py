import re
from pathlib import Path

GUIDE = Path("docs/guide.md")


def text():
    assert GUIDE.exists(), "docs/guide.md is missing"
    return GUIDE.read_text()


def test_structure():
    t = text()
    lines = t.splitlines()
    assert len(lines) < 80
    assert lines and lines[0].startswith("# ")
    sections = re.findall(r"^## (.+)$", t, flags=re.M)
    assert [s.strip() for s in sections] == ["Install", "Usage", "Configuration"]


def test_usage_shows_help():
    usage = text().split("## Usage", 1)[1].split("## Configuration", 1)[0]
    assert re.search(r"```[a-z]*\n[^`]*python -m tool --help[^`]*```", usage)


def test_configuration_documents_tool_home():
    config = text().split("## Configuration", 1)[1]
    assert "TOOL_HOME" in config and "~/.tool" in config
