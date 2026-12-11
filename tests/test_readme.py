from pathlib import Path


def test_readme_ends_with_dispatch_note():
    readme = Path(__file__).resolve().parent.parent / "README.md"
    assert readme.read_text(encoding="utf-8").splitlines()[-1] == (
        "Maintained with LedgersLab agent dispatch."
    )
