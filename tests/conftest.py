import os
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def container(tmp_path, monkeypatch):
    """``docker run`` stood in for by a shell in the folder that would be mounted,
    with only the variables the real container is given."""
    shim = tmp_path / "bin" / "docker"
    shim.parent.mkdir()
    shim.write_text(f"""#!{sys.executable}
import os, re, subprocess, sys
args = sys.argv[1:]
if args[0] != "run":
    sys.exit(0)
source = re.search(r"source=([^,]+)", args[args.index("--mount") + 1]).group(1)
given = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-e")
env = {{"PATH": {str(Path(sys.executable).parent)!r} + ":/usr/bin:/bin", **given}}
sys.exit(subprocess.run(["/bin/sh", "-c", args[-1]], cwd=source, env=env).returncode)
""")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}:{os.environ['PATH']}")
