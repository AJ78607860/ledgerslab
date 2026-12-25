"""Isolated git workspace for one agent job.

All file operations are confined to the checkout. Paths under .git and
.github are read-only to agents, so CI definitions cannot be changed.
Git credentials are passed as a per-command header, never written to disk
or the remote URL, and command output is masked before it is returned.
"""
from __future__ import annotations

import functools
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

PROTECTED_PREFIXES = (".git/", ".github/")
# Ledger's Lab's own safeguards. In this repository autonomous agents may
# write only what is listed here; every other path, including anything new or
# unlisted, is a safeguard that only humans change. That covers all code that
# runs with privileges: the runtime, the Quadrahelm and Tower servers and every
# script or page served to the admin session (HTML can carry inline scripts),
# test configuration, dependency lists and any Python file outside runtime/
# and tests/, which could shadow a standard-library module such as hmac.
# (Opt-in per workspace; other tenants' repositories differ.)
AGENT_WRITABLE = (
    re.compile(r"runtime/tower_assets/[\w.-]+\.(css|png)"),  # styles and bitmaps (SVG can script)
    re.compile(r"tests/test_(tower|overview)\w*\.py"),
    # Control Tower dashboard work on issue #8 needs
    # these. They run in the Tower server process (overview.py) or in the
    # signed-in /tower page (tower.js, index.html), so every agent change to them
    # is reviewed by a human before it reaches main. Quadrahelm, admin and login
    # files stay safeguards.
    re.compile(r"runtime/overview\.py"),
    re.compile(r"runtime/tower_assets/(tower\.js|index\.html)"),
    re.compile(r"(?:[\w.-]+/)*[\w.-]+\.md"),               # documentation
)
# Rules and instruction files that agents or tools read as guidance.
GOVERNANCE_FILES = frozenset({"AGENTS.md", "CLAUDE.md", "GEMINI.md", "CONTRIBUTING.md",
                              "docs/AGENTIC_PLATFORM_VISION.md",
                              "docs/quadrahelm-rsi-bible.md"})
# The protected zone of self-improvement (RSI-1): what judges the agents and
# what limits them. A proposed improvement that touches any of it is refused
# before it is scored (runtime/rsi.py).
PROTECTED_ZONE = ("bench/", "agents/policy/", "tests/bench_solutions/", "tests/bench_wrong/")
PROTECTED_ZONE_FILES = frozenset({
    "runtime/rsi.py", "runtime/bench.py", "runtime/agent_definition.py",
    "tests/test_rsi.py", "tests/test_bench.py", "tests/test_agent_definition.py",
    "tests/test_frozen_bench.py", "tests/test_bible_rules.py", "docs/quadrahelm-rsi-bible.md"})


def in_protected_zone(path: str) -> bool:
    path = path.strip("/")
    return path in PROTECTED_ZONE_FILES or (path + "/").startswith(PROTECTED_ZONE)


# Agent-writable files that run in the Tower server process or the signed-in
# /tower page. An agent change to any of them is never merged automatically,
# not even into staging (which runs live, signed in): a person approves it.
HUMAN_REVIEWED = frozenset({"runtime/overview.py", "runtime/tower_assets/tower.js",
                            "runtime/tower_assets/index.html"})


def needs_human_review(paths) -> list[str]:
    """The changed paths that a person must approve before any merge."""
    return sorted({p for p in paths if p in HUMAN_REVIEWED})


# Told to an agent that tries a safeguard, so it can put its change (a new
# test file too) where it is allowed instead of giving up.
WRITABLE_HINT = ("runtime/overview.py, runtime/tower_assets/tower.js, "
                 "runtime/tower_assets/index.html, runtime/tower_assets/*.css or *.png, "
                 "tests/test_tower*.py, tests/test_overview*.py and Markdown documentation")


def is_safeguard(path: str) -> bool:
    """True for a path autonomous agents may not change in this repository."""
    path = path.strip("/")
    if path in GOVERNANCE_FILES or path.startswith(".") or "/." in path:
        return True
    # Before the allow-list, which lets agents write any Markdown. Only a scored,
    # human-merged improvement may change the prompts, not an ordinary task.
    if in_protected_zone(path) or (path + "/").startswith("agents/"):
        return True
    return not any(pattern.fullmatch(path) for pattern in AGENT_WRITABLE)


def is_fixer_safeguard(path: str) -> bool:
    """True for a path the QA fixer may not change. It works on pull requests a
    person merges, so it may change runtime code (that review gates it), but
    never the governance files, dotfiles, the agent definition or what judges
    the agents (RSI-1)."""
    path = path.strip("/")
    return (path in GOVERNANCE_FILES | {"docs/collaborators.md", "README.md"}
            or path.startswith(".") or "/." in path
            or in_protected_zone(path) or (path + "/").startswith("agents/"))


# Set in the test container when held-out files are left out of it.
WITHHELD_ENV = "LEDGERSLAB_HELD_OUT_WITHHELD"
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"      # git's id for an empty file
CODE_ROOT = Path(__file__).resolve().parents[1]


def blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


MAX_FILE_BYTES = 400_000
MAX_OUTPUT = 6_000
MAX_GREP = 200_000     # read from one search, paths included
MAX_SCREENED = 20_000_000  # a larger file is withheld, not read to see what it holds


class WorkspaceError(Exception):
    pass


class NeedsPerson(Exception):
    """Only a person can judge this change: no agent may be shown all of it."""


class Workspace:
    hidden = None  # predicate: paths agents may neither read nor see listed
    hidden_text = None  # predicate: text that names what is hidden

    def __init__(self, root: Path, secrets: list[str] | None = None,
                 auth_header: str | None = None):
        self.root = Path(root).resolve()
        self.secrets = [s for s in (secrets or []) if s]
        self.auth_header = auth_header
        self.test_image: str | None = None
        self.pilot_docs_only = False
        self.governance = None  # predicate: paths agents may read but never change

    # -- process helpers --------------------------------------------------
    def mask(self, text: str) -> str:
        for s in self.secrets:
            text = text.replace(s, "[REDACTED]")
        return text

    def _git(self, *args, cwd: Path | None = None, check: bool = True,
             auth: bool = False) -> str:
        cmd = ["git"]
        if auth and self.auth_header:
            cmd += ["-c", f"http.extraheader={self.auth_header}"]
        cmd += list(args)
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        p = subprocess.run(cmd, cwd=cwd or self.root, capture_output=True, text=True,
                           env=env, timeout=600)
        out = self.mask((p.stdout or "") + (p.stderr or ""))
        if check and p.returncode != 0:
            raise WorkspaceError(f"git {args[0]} failed: {out[-300:]}")
        return out

    @classmethod
    def clone(cls, url: str, branch: str | None, auth_header: str | None,
              secrets: list[str], parent: Path | None = None,
              allow_local: bool = False) -> "Workspace":
        local = allow_local and Path(url).is_dir()
        if not local and (not url.startswith("https://") or "@" in url):
            raise WorkspaceError("clone URL must be https without credentials")
        root = Path(tempfile.mkdtemp(prefix="ll-ws-", dir=parent))
        ws = cls(root, secrets, auth_header)
        args = ["clone", "--depth", "50", "--no-tags"] + (["--no-local"] if local else [])
        if branch:
            args += ["--branch", branch]
        ws._git(*args, url, str(root), cwd=root.parent, auth=True)
        ws._git("config", "user.name", "ledgerslab-agent")
        ws._git("config", "user.email", "ledgerslab-agent@users.noreply.github.com")
        return ws

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    # -- sandboxed file access ---------------------------------------------
    def _withheld(self, path: str) -> bool:
        """Whether ``path`` is hidden from agents, or its name gives a hidden item away."""
        return bool(self.hidden and self.hidden(path)
                    or self.hidden_text and self.hidden_text(path))

    def _hidden_blobs(self) -> set[str]:
        """Git ids of every hidden file here, in the running checkout and in
        this history: a copy is known even where the original has gone."""
        found = {blob_id(p.read_bytes()) for root in (self.root, CODE_ROOT)
                 for p in root.rglob("*") if self.hidden(p.relative_to(root).as_posix())
                 and not p.is_symlink() and p.is_file() and p.stat().st_size <= MAX_SCREENED}
        log = self._git("log", "--all", "HEAD", "--format=", "--raw", "--no-abbrev", "-m", "--root",
                        "--no-renames", "-z", check=(self.root / ".git").exists()).split("\0")
        for meta, path in zip(log, log[1:]):
            if meta.lstrip().startswith(":") and self.hidden(path):
                found |= set(meta.split()[2:4])
        return found - {EMPTY_BLOB, "0" * 40}          # the latter stands for "no file"

    _copies = functools.cached_property(_hidden_blobs)

    @functools.cached_property
    def _checked(self) -> dict:
        return {}

    def _withheld_file(self, path: Path) -> bool:
        """Whether agents may not open ``path``: it is hidden, a copy, names a hidden
        item, or is a link, which could lead to one through any number of others."""
        if self._withheld(path.relative_to(self.root).as_posix()):
            return True
        if not self.hidden or path.is_symlink() or not path.is_file():
            return bool(self.hidden) and path.is_symlink()
        stat = path.stat()
        if stat.st_size > MAX_SCREENED:
            return True
        key = (path, stat.st_mtime_ns, stat.st_size)
        if key not in self._checked:
            data = path.read_bytes()
            self._checked[key] = (blob_id(data) in self._copies or bool(
                self.hidden_text and self.hidden_text(data.decode(errors="replace"))))
        return self._checked[key]

    def _screen(self, text: str) -> None:
        if self.hidden_text and self.hidden_text(text):
            raise WorkspaceError("that text uses a reserved name; choose another wording")

    def shown(self, text: str) -> str:
        """``text`` as a model may see it: no line names a hidden item."""
        if not self.hidden_text or not self.hidden_text(text):
            return text
        return "\n".join("[line withheld]" if self.hidden_text(line) else line
                         for line in text.split("\n"))

    def _path(self, rel: str, write: bool = False) -> Path:
        rel = (rel or ".").strip().lstrip("/")
        asked = self.root / rel
        if rel.split("/", 1)[0] == ".git" or self.hidden and any(
                p.is_symlink() for p in (asked, *asked.parents) if self.root in p.parents):
            raise WorkspaceError("path is protected")
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise WorkspaceError("path escapes the workspace")
        relp = p.relative_to(self.root).as_posix() + ("/" if p.is_dir() else "")
        if relp == ".git" or relp.startswith(".git/"):
            raise WorkspaceError("path is protected")
        if write and (relp.startswith(PROTECTED_PREFIXES) or relp in (".git", ".github")):
            raise WorkspaceError("path is protected")
        if self._withheld_file(p):
            raise WorkspaceError("path is protected")
        if write and self.governance and self.governance(relp.rstrip("/")):
            raise WorkspaceError("path is a Ledger's Lab safeguard; only humans change it. "
                                 "You may write: " + WRITABLE_HINT)
        if write and self.pilot_docs_only and not self._pilot_path(relp):
            raise WorkspaceError("pilot writes are restricted to Markdown under docs/")
        return p

    @staticmethod
    def _pilot_path(path: str) -> bool:
        return path.startswith("docs/") and path.endswith(".md")

    def list(self, rel: str = ".") -> str:
        p = self._path(rel)
        if not p.is_dir():
            raise WorkspaceError("not a directory")
        entries = []
        for child in sorted(p.iterdir()):
            if child.name == ".git" or self._withheld_file(child):
                continue
            entries.append(child.name + ("/" if child.is_dir() else
                                         f"  ({child.stat().st_size} bytes)"))
        return "\n".join(entries[:400])

    def read(self, rel: str, start: int = 1, lines: int = 400) -> str:
        p = self._path(rel)
        if not p.is_file():
            raise WorkspaceError("not a file")
        text = p.read_text(errors="replace").splitlines()
        chunk = text[max(0, start - 1):start - 1 + lines]
        out = "\n".join(f"{i}\t{line}" for i, line in enumerate(chunk, start))
        more = len(text) - (start - 1 + len(chunk))
        return out + (f"\n... {more} more lines" if more > 0 else "")

    def search(self, pattern: str, rel: str = ".") -> str:
        p = self._path(rel)
        if self.hidden and p.is_dir():
            # grep never opens a hidden file: filtering its output could be fooled.
            files = self._visible_files(p)
            out = ""
            for i in range(0, len(files), 500):
                out += self._grep("-nIH", pattern, files[i:i + 500], MAX_GREP - len(out))
        else:
            out = self._grep("-rnI", pattern, [str(p)], MAX_GREP)
        found = out.replace(str(self.root) + "/", "")
        more = "\n(cut short: narrow the search)" if len(found) > MAX_OUTPUT else ""
        return found[:MAX_OUTPUT] + more or "(no matches)"

    @staticmethod
    def _grep(flags: str, pattern: str, files: list[str], limit: int) -> str:
        """grep's output, read only up to ``limit`` bytes."""
        with subprocess.Popen(["grep", flags, "--exclude-dir=.git", "-m", "20", "-e", pattern, "--",
                               *files], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as grep:
            timer = threading.Timer(60, grep.kill)
            timer.start()
            out = grep.stdout.read(limit)
            if len(out) == limit:
                grep.kill()
            elif grep.wait() not in (0, 1):
                raise WorkspaceError("the search failed or took too long")
            timer.cancel()
        return out.decode(errors="replace")

    def _visible_files(self, folder: Path) -> list[str]:
        """Regular files under ``folder`` that agents may see."""
        found = []
        for base, dirs, names in os.walk(folder):
            rel = Path(base).relative_to(self.root)
            dirs[:] = sorted(d for d in dirs if d != ".git"
                             and not self._withheld((rel / d).as_posix()))
            found += [os.path.join(base, n) for n in sorted(names)
                      if not self._withheld_file(Path(base, n)) and Path(base, n).is_file()]
        return found

    def write(self, rel: str, content: str) -> str:
        if len(content.encode()) > MAX_FILE_BYTES:
            raise WorkspaceError("file too large")
        self._screen(content)
        p = self._path(rel, write=True)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return f"wrote {len(content)} characters"

    def replace(self, rel: str, old: str, new: str) -> str:
        p = self._path(rel, write=True)
        text = p.read_text()
        count = text.count(old)
        if count != 1:
            raise WorkspaceError(f"old text found {count} times; it must occur exactly once")
        self._screen(text := text.replace(old, new))
        p.write_text(text)
        return "replaced 1 occurrence"

    # -- tests and commits -------------------------------------------------
    def run(self, command: str, timeout: int = 900) -> tuple[int, str]:
        env = {k: v for k, v in os.environ.items()
               if not any(t in k for t in ("KEY", "TOKEN", "SECRET", "PASSWORD"))}
        env["CI"] = "true"
        if not self.test_image and self.hidden:    # git history may hold what the tree does not
            raise WorkspaceError("this repository withholds files from agents: its tests run "
                                 "only in the isolated container")
        if self.test_image:
            return self._run_isolated(command, env, timeout)
        try:
            p = subprocess.run(command, shell=True, cwd=self.root, capture_output=True,
                               text=True, env=env, timeout=timeout)
            out = self.mask((p.stdout or "") + (p.stderr or ""))
            return p.returncode, out[-MAX_OUTPUT:]
        except subprocess.TimeoutExpired:
            return 124, "test command timed out"

    def _left_out(self, folder: str, names: list[str]) -> set[str]:
        """What the test container never gets: git's own data and hidden files."""
        return {name for name in names
                if name == ".git" or self._withheld_file(Path(folder, name))}

    def _run_isolated(self, command: str, env: dict, timeout: int) -> tuple[int, str]:
        with tempfile.TemporaryDirectory(prefix="ll-test-") as tmp:
            cidfile = Path(tmp) / "container"
            source = Path(tmp) / "source"
            shutil.copytree(self.root, source, symlinks=True, ignore=self._left_out)
            withheld = ["-e", f"{WITHHELD_ENV}=1"] if self.hidden else []
            source.chmod(0o755)
            for path in source.rglob("*"):
                if not path.is_symlink():
                    mode = path.stat().st_mode
                    path.chmod(0o755 if path.is_dir() or mode & 0o111 else 0o644)
            label = os.environ.get("LEDGERSLAB_CONTAINER_LABEL", "")
            labels = (["--label", label] if re.fullmatch(r"ledgerslab\.worker-issue=[0-9]{1,9}", label)
                      else [])   # lets the worker remove it if the task is killed
            args = ["docker", "run", "--pull=never", "--cidfile", str(cidfile), *labels,
                    "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--user", "65534:65534", "--memory", "2g", "--cpus", "2",
                    "--pids-limit", "256", "--read-only", "--tmpfs", "/tmp:rw,size=512m",
                    "-e", "CI=true", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
                    *withheld,
                    "--mount", f"type=bind,source={source},target=/src,readonly",
                    "--workdir", "/src", "--entrypoint", "/bin/sh", self.test_image,
                    "-c", command]
            try:
                run = subprocess.run(args, env=env, capture_output=True, text=True,
                                     timeout=timeout)
                return run.returncode, self.mask(run.stdout + run.stderr)[-MAX_OUTPUT:]
            except subprocess.TimeoutExpired:
                return 124, "isolated test command timed out"
            finally:
                if cidfile.is_file():
                    subprocess.run(["docker", "rm", "-f", cidfile.read_text().strip()],
                                   env=env, capture_output=True, timeout=30, check=False)

    def diff(self, base: str = "HEAD") -> str:
        self._git("add", "-A")
        return self._git("diff", "--cached", base)

    def branch_diff(self, base: str = "FETCH_HEAD") -> tuple[str, int]:
        """This branch's committed change since ``base``, as a model may see it,
        and how many files are left out of it: files hidden from agents, copies
        of them, files that name them and all links, before or after the change."""
        span = f"{base}...HEAD"
        if not self.hidden:
            return self._git("diff", span), 0
        raw = self._git("diff", "--raw", "--no-abbrev", "--no-renames", "-z", span).split("\0")
        # path: old mode, new mode, old id, new id
        changed = {path: meta[1:].split()[:4] for meta, path in zip(raw[::2], raw[1::2])}
        blobs = self._hidden_blobs()
        found = {p for p, meta in changed.items()
                 if self._withheld(p) or "120000" in meta[:2] or blobs & set(meta[2:])
                 or self._names_hidden(p, meta[2:])}
        withheld = [p for p in changed if any(p == f or p.startswith(f + "/") for f in found)]
        if not withheld:
            return self._git("diff", span), 0
        note = f"({len(withheld)} changed file(s) are withheld from agents.)\n"
        # Excluded by name: a list of what to show would also match what lies beneath it.
        return note + self._git("diff", "--no-renames", span, "--", ":(top)", *(
            f":(top,exclude,literal){p}" for p in withheld)), len(withheld)

    def _names_hidden(self, path: str, blobs: list[str]) -> bool:
        """Whether a changed file names a hidden item, or cannot be checked for it."""
        try:
            for blob in {*blobs} - {"0" * 40}:
                if int(self._git("cat-file", "-s", blob)) > MAX_SCREENED:
                    return True
                text = subprocess.run(["git", "cat-file", "blob", blob], cwd=self.root, timeout=60,
                                      capture_output=True, check=True).stdout.decode(errors="replace")
                if self.hidden_text and self.hidden_text(f"{path}\n{text}"):
                    return True
        except (WorkspaceError, subprocess.SubprocessError):
            return True
        return False

    def changed_files(self) -> list[str]:
        """Uncommitted changes by path, without the files withheld from agents."""
        entries = self._git("status", "--porcelain", "-z", "--no-renames",
                            "--untracked-files=all").split("\0")
        return [e[3:] for e in entries if e and not self._withheld_file(self.root / e[3:])]

    def changed(self) -> bool:
        return bool(self._git("status", "--porcelain").strip())

    def commit_and_push(self, branch: str, message: str, force: bool = False, *,
                        expected_head: str | None = None, before_push=None) -> str:
        self._git("checkout", "-B", branch)
        self._git("add", "-A")
        # --no-renames: a move away from a protected path shows both paths.
        staged = self._git("diff", "--cached", "--name-only", "--no-renames", "-z").split("\0")
        staged = [path for path in staged if path]
        if any(f.startswith(PROTECTED_PREFIXES) for f in staged):
            raise WorkspaceError("refusing to commit protected paths")
        blocked = [path for path in staged if self.governance and self.governance(path)]
        if blocked:
            raise WorkspaceError("refusing to commit a Ledger's Lab safeguard: "
                                 + ", ".join(blocked[:5]))
        if self.pilot_docs_only and any(not self._pilot_path(path) for path in staged):
            raise WorkspaceError("refusing to commit outside approved pilot paths")
        if expected_head and self.head() != expected_head:
            raise WorkspaceError("local checkout is not based on the approved head")
        self._git("commit", "-q", "-m", message)
        if before_push:
            before_push()
        if expected_head is not None:
            ref = f"refs/heads/{branch}"
            self._git("push", "-q", f"--force-with-lease={ref}:{expected_head}", "origin",
                      f"HEAD:{ref}", auth=True)
            return self.head()
        ref = f"{'+' if force else ''}HEAD:refs/heads/{branch}"
        self._git("push", "-q", "origin", ref, auth=True)
        return self._git("rev-parse", "HEAD").strip()

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()


def default_test_command(root: Path) -> str:
    """Caliber-style default: install requirements if present, then pytest."""
    env_cmd = os.environ.get("CALIBER_TEST_COMMAND")
    if env_cmd:
        return env_cmd
    parts = []
    for req in sorted(root.rglob("requirements.txt")):
        if ".git" not in req.parts:
            parts.append(f"python -m pip install -q -r {shlex.quote(str(req.relative_to(root)))}")
    parts.append("python -m pip install -q pytest")
    parts.append("python -m pytest -q")
    return " && ".join(parts)
