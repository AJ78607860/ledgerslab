"""Quality gate: no credentials or private identifiers in tracked files."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = {
    "private key block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "OpenAI-style key": re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{32,}"),
    "GitHub token": re.compile(r"\bgh[posu]_[A-Za-z0-9]{30,}"),
    "OpenRouter key": re.compile(r"\bsk-or-v1-[a-f0-9]{32,}"),
}


def tracked_files():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    return [ROOT / f for f in out.stdout.split() if (ROOT / f).is_file()]


def test_no_secrets_in_tracked_files():
    hits = []
    for path in tracked_files():
        text = path.read_text(errors="ignore")
        for name, pat in PATTERNS.items():
            if pat.search(text):
                hits.append(f"{path.relative_to(ROOT)}: {name}")
    assert not hits, hits


def test_workflows_never_echo_secrets_or_ids():
    for wf in (ROOT / ".github" / "workflows").glob("*.yml"):
        text = wf.read_text()
        assert not re.search(r"echo[^\n]*\$\{\{\s*secrets\.", text), wf.name
        assert "permissions:" in text, f"{wf.name} must declare least-privilege permissions"
