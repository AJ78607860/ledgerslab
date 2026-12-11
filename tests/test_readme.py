from pathlib import Path


def test_readme_ends_with_dispatch_note():
    readme = Path(__file__).resolve().parent.parent / "README.md"
    assert readme.read_text(encoding="utf-8").splitlines()[-1] == (
        "Maintained with LedgersLab agent dispatch."
    )


def test_start_here_links_to_autonomous_execution_after_engineering_rules():
    readme = Path(__file__).resolve().parent.parent / "README.md"
    start_here = readme.read_text(encoding="utf-8").split("## Start here\n", 1)[1]
    bullets = start_here.split("\n\n", 1)[0].splitlines()
    engineering_rules = bullets.index("- [Engineering rules](AGENTS.md)")
    assert bullets[engineering_rules + 1] == (
        "- [Autonomous execution](docs/autonomous.md)"
    )
