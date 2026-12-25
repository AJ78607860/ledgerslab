"""The versioned agent definition: what an agent is told and how it is run.

Prompts, tool lists, routing and harness settings are data files under
``agents/`` with one version tag, so two versions can be compared (RSI-6).

What limits an agent is not in the definition. Which actions a mode may ever
use is fixed below, and the range each number must stay in is read from
``agents/policy/caps.json`` in the running checkout, never from the version
being loaded, so a proposed definition cannot raise its own limits (RSI-1).
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS_DIR = ROOT / "agents"
FORMAT = "ledgerslab-agents-v1"
VERSION = re.compile(r"agents-v[0-9]+(?:\.[0-9]+){0,2}")
MAX_FILE = 40_000

MODES = ("build", "improve", "verify", "redteam")
READ_TOOLS = frozenset({"list", "read", "search", "run_tests"})
WRITE_TOOLS = frozenset({"write", "replace"})
TOOLS = READ_TOOLS | WRITE_TOOLS
# The most a definition may offer each mode. The final check stays read-only.
ALLOWED_TOOLS = {mode: READ_TOOLS if mode == "verify" else TOOLS for mode in MODES}

TEXTS = {**{f"role-{mode}": () for mode in MODES}, "rules": (), "docs-only": (),
         "peer-review": (), "protocol": ("{actions}", "{max_steps}", "{max_note}")}
REPLIES = {"cut_off": (), "empty": (), "no_json": (), "invalid": ("{problem}",),
           "free_retry": (), "truncated": (), "steps_remaining": ("{remaining}",),
           "act_now": (), "finish_now": (), "verdict_now": ()}
BRIEFS = {"revision_build": (), "revision_review": (), "resuming": (),
          "earlier_builders": ("{reasons}",), "strategic_reference": ("{bible}",)}
FILES = frozenset({"manifest.json", "tools.json", "routing.json", "harness.json",
                   "prompts/replies.json", "prompts/briefs.json",
                   *(f"prompts/{name}.md" for name in TEXTS)})
# In agents/ but not part of a version: the protected policy and the guide.
NOT_PART = ("policy/", "README.md")


class DefinitionError(ValueError):
    """The definition is malformed or outside its limits."""


def fill(text: str, **values) -> str:
    """Put values into a template. One pass, so a value is never expanded."""
    return re.sub(r"\{(\w+)\}",
                  lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0), text)


@dataclass(frozen=True)
class Definition:
    version: str
    digest: str
    texts: dict
    replies: dict
    briefs: dict
    actions: dict
    modes: dict
    endings: dict
    routing: dict
    harness: dict

    def offered(self, mode: str) -> tuple:
        return tuple(self.modes[mode])

    def system(self, mode: str, max_steps: int, docs_only: bool = False) -> str:
        actions = "\n".join([*(self.actions[t] for t in self.modes[mode]), self.endings[mode]])
        scope = f"\n\n{self.texts['docs-only']}" if docs_only else ""
        protocol = fill(self.texts["protocol"], actions=actions, max_steps=max_steps,
                        max_note=self.harness["max_note"])
        return f"{self.texts[f'role-{mode}']}\n\n{self.texts['rules']}{scope}\n\n{protocol}"


def _json(files: dict, name: str) -> dict:
    try:
        data = json.loads(files[name])
    except ValueError:
        raise DefinitionError(f"agents/{name} is not valid JSON") from None
    if not isinstance(data, dict):
        raise DefinitionError(f"agents/{name} must be an object")
    return data


def _keys(data, expected, name: str) -> None:
    if not isinstance(data, dict) or set(data) != set(expected):
        raise DefinitionError(f"agents/{name} must have exactly: {', '.join(sorted(expected))}")


def _texts(data: dict, expected: dict, name: str) -> None:
    _keys(data, expected, name)
    for key, needed in expected.items():
        if not isinstance(data[key], str) or not data[key].strip():
            raise DefinitionError(f"agents/{name}: {key} must be text")
        if any(data[key].count(field) != 1 for field in needed):
            raise DefinitionError(f"agents/{name}: {key} must use {', '.join(needed)} once")


def _numbers(data: dict, caps: dict, name: str) -> None:
    _keys(data, caps, name)
    for key, (low, high) in caps.items():
        value = data[key]
        kinds = (int, float) if isinstance(low, float) else (int,)
        if type(value) not in kinds or not low <= value <= high:
            raise DefinitionError(f"agents/{name}: {key} must be from {low} to {high} "
                                  "(agents/policy/caps.json)")


def policy(name: str) -> dict:
    """A protected policy file, always from the running checkout."""
    return json.loads((AGENTS_DIR / "policy" / f"{name}.json").read_text(encoding="utf-8"))


def parse(raw: dict[str, bytes]) -> Definition:
    """A definition from its files, by path under ``agents/``; strict, so an
    unknown file or setting is an error rather than silently ignored."""
    if set(raw) != FILES:
        odd = sorted(set(raw) ^ FILES)
        raise DefinitionError(f"agents/ has missing or unexpected files: {', '.join(odd)[:300]}")
    if any(len(content) > MAX_FILE for content in raw.values()):
        raise DefinitionError("a definition file is too large")
    try:
        files = {name: content.decode("utf-8") for name, content in raw.items()}
    except UnicodeDecodeError:
        raise DefinitionError("definition files must be UTF-8") from None
    manifest = _json(files, "manifest.json")
    _keys(manifest, ("format", "version"), "manifest.json")
    if manifest["format"] != FORMAT or not VERSION.fullmatch(str(manifest["version"])):
        raise DefinitionError("agents/manifest.json: unknown format or version tag")
    # Text files end with one line break, which is not part of the prompt.
    texts = {name: files[f"prompts/{name}.md"].removesuffix("\n") for name in TEXTS}
    _texts(texts, TEXTS, "prompts")
    replies, briefs = _json(files, "prompts/replies.json"), _json(files, "prompts/briefs.json")
    _texts(replies, REPLIES, "prompts/replies.json")
    _texts(briefs, BRIEFS, "prompts/briefs.json")
    tools = _json(files, "tools.json")
    _keys(tools, ("actions", "modes", "endings"), "tools.json")
    _texts(tools["actions"], dict.fromkeys(TOOLS, ()), "tools.json actions")
    _texts(tools["endings"], dict.fromkeys(MODES, ()), "tools.json endings")
    _keys(tools["modes"], MODES, "tools.json modes")
    for mode, offered in tools["modes"].items():
        if (not isinstance(offered, list) or not all(isinstance(t, str) for t in offered)
                or len(set(offered)) != len(offered) or not set(offered) <= ALLOWED_TOOLS[mode]):
            raise DefinitionError(f"agents/tools.json: {mode} lists a tool it may not have")
    caps = policy("caps")
    routing, harness = _json(files, "routing.json"), _json(files, "harness.json")
    _numbers(routing, caps["routing"], "routing.json")
    _numbers(harness, caps["harness"], "harness.json")
    digest = hashlib.sha256()
    for name in sorted(raw):
        digest.update(f"{name}\0{len(raw[name])}\0".encode() + raw[name])
    return Definition(manifest["version"], digest.hexdigest(), texts, replies, briefs,
                      tools["actions"], tools["modes"], tools["endings"], routing, harness)


def load(root: Path = AGENTS_DIR) -> Definition:
    raw = {}
    if root.is_symlink():
        raise DefinitionError("agents/ may not be a link")
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        if name.startswith(NOT_PART):
            continue
        if path.is_symlink():
            raise DefinitionError("agents/ may hold only plain files")
        if path.is_file():
            raw[name] = b""                  # parse refuses a name it does not know
            if name in FILES:
                with path.open("rb") as file:
                    raw[name] = file.read(MAX_FILE + 1)
    return parse(raw)


@functools.cache
def current() -> Definition:
    """The definition in the running checkout."""
    return load()


def git(repo: Path, *args: str) -> bytes:
    run = subprocess.run(["git", "--no-replace-objects", *args], cwd=repo,
                         capture_output=True, timeout=120)
    if run.returncode:
        raise DefinitionError(f"git {args[0]} failed")
    return run.stdout


def at_commit(repo: Path, commit: str) -> Definition:
    """The definition as committed, read as data: nothing from it is run."""
    raw = {}
    for entry in git(repo, "ls-tree", "-r", "-l", "-z", commit, "--", "agents/").split(b"\0"):
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        mode, _, blob, size = meta.decode().split()
        name = path.decode("utf-8", "replace").removeprefix("agents/")
        if name.startswith(NOT_PART):
            continue
        if mode not in ("100644", "100755"):      # read as data, so either will do
            raise DefinitionError("agents/ may hold only plain files")
        if name in FILES and int(size) > MAX_FILE:
            raise DefinitionError("a definition file is too large")
        raw[name] = git(repo, "cat-file", "blob", blob) if name in FILES else b""
    return parse(raw)
