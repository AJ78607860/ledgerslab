import os
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def container(tmp_path, monkeypatch):
    """``docker run`` stood in for by a shell in the folder that would be mounted,
    with only the variables the real container is given. It isolates nothing, so it
    refuses a command without the options that make the real one do so."""
    shim = tmp_path / "bin" / "docker"
    shim.parent.mkdir()
    shim.write_text(f"""#!{sys.executable}
import os, re, subprocess, sys
args = sys.argv[1:]
if args[0] != "run":
    sys.exit(0)
options = args[:args.index("--entrypoint")]
given = lambda name: [b for a, b in zip(options, options[1:]) if a == name]
kept = {{"--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only"}}
bind = re.fullmatch(r"type=bind,source=([^,]+),target=/src,readonly", *given("--mount"))
if not kept <= set(options) or not bind or given("--user") != ["65534:65534"]:
    sys.exit("the real container would not be isolated")
source = bind.group(1)
env = {{"PATH": {str(Path(sys.executable).parent)!r} + ":/usr/bin:/bin",
        **dict(e.split("=", 1) for e in given("-e"))}}
sys.exit(subprocess.run(["/bin/sh", "-c", args[-1]], cwd=source, env=env).returncode)
""")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}:{os.environ['PATH']}")
