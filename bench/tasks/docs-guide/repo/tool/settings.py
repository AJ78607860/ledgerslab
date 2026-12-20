import os
from pathlib import Path


def home() -> Path:
    """Where the tool keeps its files: TOOL_HOME, or ~/.tool when unset."""
    return Path(os.environ.get("TOOL_HOME") or Path.home() / ".tool")
