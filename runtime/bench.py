"""Benchmark set: a fixed set of tasks that every change to models, prompts or
policy must pass, on quality and cost, before it goes live.

Phase two of the agent economics strategy (docs/agent-economics.md,
docs/benchmarks.md). Each task in ``bench/tasks/<id>/`` has:

- ``task.json``: its brief, size, kind, the visible test command and the
  acceptance command;
- ``repo/``: a small working repository, with visible tests;
- ``accept/``: hidden acceptance tests, copied in only **after** the agent has
  finished, so it cannot see or game them.

A run gives every task to every model as builder, using the production agent
loop and policy, and records for each: whether the hidden tests passed, cost,
calls, tokens (input, cached, reasoning, output), steps, unreadable replies,
time and the failure reason. ``compare`` fails when a candidate run lowers
the pass rate or raises the cost per pass beyond the allowed margin.

Paid runs need ``--paid``, ``LEDGERSLAB_PAID_CALLS=enabled`` and a spending
cap; the suite stops when the cap is reached. Hidden tests run through the
same workspace as production tests: isolated in Docker when
``LEDGERSLAB_TEST_IMAGE`` is set, otherwise as a subprocess without
credential-looking environment variables.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .agent import Agent
from .budget import BudgetRefused
from .live_pilot import stage_numbers
from .providers import ProviderError
from .workspace import Workspace

BENCH_DIR = Path(__file__).resolve().parents[1] / "bench" / "tasks"
REVIEW_DIR = BENCH_DIR.parent / "reviews"
FORMAT = "ledgerslab-bench-v1"
MANIFEST = BENCH_DIR.parent / "manifest.json"
MANIFEST_FORMAT = "quadrahelm-bench-manifest-v1"


@dataclass(frozen=True)
class BenchTask:
    id: str
    size: str
    kind: str
    brief: str
    test: str
    accept: str
    root: Path


def load_tasks(root: Path = BENCH_DIR, only: list[str] | None = None,
               among: set[str] | None = None) -> list[BenchTask]:
    """The tasks in ``root``. With ``among``, no other task's files are opened."""
    tasks = []
    for spec in sorted(root.glob("*/task.json")):
        if among is not None and spec.parent.name not in among:
            continue
        data = json.loads(spec.read_text())
        task = BenchTask(data["id"], data.get("size", "small"), data.get("kind", ""),
                         data["brief"], data["test"], data["accept"], spec.parent)
        if task.id != spec.parent.name or not (task.root / "repo").is_dir() \
                or not (task.root / "accept").is_dir():
            raise ValueError(f"benchmark task {spec.parent.name} is malformed")
        if only is None or task.id in only:
            tasks.append(task)
    if only and {t.id for t in tasks} != set(only):
        raise ValueError(f"unknown benchmark tasks: {sorted(set(only) - {t.id for t in tasks})}")
    return tasks


def copy_tree(src: Path, dst: Path) -> None:
    """Copy a task's files to a working folder the caller can change.

    ``shutil.copytree`` keeps each file's and folder's permissions, so a copy
    of a read-only checkout stays read-only. Agents run the test suite on
    exactly such a checkout (a read-only mount, as an unprivileged user), so
    the copy is made writable by its owner: otherwise every benchmark test
    fails there, and with it every agent build of this repository."""
    shutil.copytree(src, dst, dirs_exist_ok=True, copy_function=shutil.copyfile)
    for path in (dst, *dst.rglob("*")):
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() else 0o644)


# -- the frozen benchmark ("Quadrahelm Bench") -----------------------------------
# bench/manifest.json pins every task and review case, and splits them into a
# public and a held-out set. A held-out item appears there, and in every log and
# scorecard, only as a hash of its id (RSI-4). That is not secrecy: the ids are
# folder names in a public repository (docs/benchmarks.md).

@functools.cache
def manifest() -> dict:
    return _shaped(json.loads(MANIFEST.read_text()))


def _shaped(data) -> dict:
    """``data`` if it has the shape of a manifest, so that using it cannot fail."""
    def pins(split, kind):
        found = data[split][kind]
        return isinstance(found, dict) and all(
            isinstance(p, dict) and isinstance(p.get("source_commit"), str)
            for p in found.values())
    try:
        ok = (data["format"] == MANIFEST_FORMAT and isinstance(data["version"], str)
              and data["version"] and all(pins(split, kind) for split in ("public", "held_out")
                                          for kind in ("tasks", "reviews")))
    except (KeyError, TypeError, IndexError):
        ok = False
    if not ok:
        raise ValueError("bench/manifest.json is not a benchmark manifest")
    return data


def id_hash(item: str) -> str:
    return hashlib.sha256(b"quadrahelm-bench\0" + item.encode()).hexdigest()


def tree_digest(root: Path) -> str:
    """One digest for a folder: every file's path and content. Bytecode and
    test caches left by a run are not part of a task."""
    digest = hashlib.sha256()
    for path in (root, *sorted(root.rglob("*"))):
        rel = path.relative_to(root)
        if path.is_symlink():
            raise ValueError("a benchmark task may not hold links")
        if path.is_file() and not {"__pycache__", ".pytest_cache"} & set(rel.parts):
            content = path.read_bytes()
            digest.update(f"{rel.as_posix()}\0{len(content)}\0".encode() + content)
    return digest.hexdigest()


def task_pins(root: Path) -> dict:
    """What is frozen: the brief and commands, the starting repository, its
    visible tests and the acceptance criteria."""
    if root.is_symlink() or (root / "task.json").is_symlink():
        raise ValueError("a benchmark task may not hold links")
    return {"brief": hashlib.sha256((root / "task.json").read_bytes()).hexdigest(),
            "repo": tree_digest(root / "repo"),
            "tests": tree_digest(root / "repo" / "tests"),
            "accept": tree_digest(root / "accept")}


def review_pins(root: Path) -> dict:
    return {"case": tree_digest(root)}


def _expected(pins: dict) -> dict:
    return {k: v for k, v in pins.items() if k != "source_commit"}


def verify_freeze(repo: Path | None = None, data: dict | None = None) -> None:
    """The trusted check of the whole frozen set, held-out items included: what
    is on disk matches the pins, and so does the commit each pin names. It needs
    the full history. Errors never name an item."""
    repo = repo or BENCH_DIR.parents[1]
    data = manifest() if data is None else _shaped(data)
    for kind, pinned in (("tasks", task_pins), ("reviews", review_pins)):
        folders = _items(repo / "bench" / kind)
        matched: list[str] = []
        for split, key in (("public", str), ("held_out", id_hash)):
            pins = data[split][kind]
            found = {key(name): folder for name, folder in folders.items() if key(name) in pins}
            matched += [folder.name for folder in found.values()]
            if set(found) != set(pins) or not all(
                    _holds(folder, pinned, _expected(pins[k])) for k, folder in found.items()):
                raise ValueError(f"the {split} {kind} do not match bench/manifest.json")
            for k, folder in found.items():
                if not _was_at(repo, pins[k]["source_commit"], f"bench/{kind}/{folder.name}",
                               pinned, _expected(pins[k])):
                    raise ValueError(f"a pin of the {split} {kind} names a commit that is missing "
                                     "here or holds something else")
        if len(matched) != len(set(matched)):
            raise ValueError(f"bench/manifest.json pins one of the {kind} in both sets")
        if set(matched) != set(folders):
            raise ValueError(f"bench/{kind} holds an item that bench/manifest.json does not pin")


def _items(root: Path) -> dict[str, Path]:
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("bench/ and the folders in it may not be links")
    try:
        return {p.name: p for p in root.iterdir() if p.is_dir()}
    except OSError:
        raise ValueError(f"bench/{root.name} cannot be read") from None


def _holds(folder: Path, pinned, expected: dict) -> bool:
    try:
        return pinned(folder) == expected
    except (OSError, ValueError):      # an OSError would name the item
        return False


def _was_at(repo: Path, commit: str, path: str, pinned, expected: dict) -> bool:
    """Whether ``path`` at ``commit`` has the pinned content."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        return False

    def git(*args) -> bytes:
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, timeout=60,
                              check=True).stdout

    try:
        # A tree or a tag would not say when it was frozen.
        if git("cat-file", "-t", commit).strip() != b"commit":
            return False
        # Not git archive: a repository's attributes can change what that exports.
        entries = git("ls-tree", "-rz", commit, "--", path).split(b"\0")
        with tempfile.TemporaryDirectory(prefix="freeze-") as tmp:
            for entry in filter(None, entries):
                meta, name = entry.split(b"\t", 1)
                mode, _, blob = meta.decode().split()
                if mode not in ("100644", "100755"):       # a link or a submodule
                    return False
                file = Path(tmp, os.fsdecode(name))
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(git("cat-file", "blob", blob))
            return _holds(Path(tmp) / path, pinned, expected)
    except subprocess.SubprocessError:         # its text would name the item
        return False


def is_held_out(item: str, kind: str = "tasks") -> bool:
    return id_hash(item) in manifest()["held_out"][kind]


def is_held_out_path(path: str) -> bool:
    """A repository path holding a held-out task, its answer or its cases."""
    parts = path.strip("/").split("/")
    kind = {"bench/tasks": "tasks", "tests/bench_solutions": "tasks",
            "tests/bench_wrong": "tasks", "bench/reviews": "reviews"}.get("/".join(parts[:2]))
    return bool(kind and parts[2:]) and is_held_out(parts[2], kind)


def names_held_out(text: str) -> bool:
    """Whether ``text`` holds a held-out id, also as words joined by spaces or underscores."""
    text = text.lower()
    if any(p.name in text for root in (BENCH_DIR, REVIEW_DIR) for p in root.iterdir()
           if is_held_out(p.name, root.name)):
        return True
    held = {h for pins in manifest()["held_out"].values() for h in pins}
    for name in set(re.findall(r"[a-z0-9]+(?:[-_ ][a-z0-9]+)+", text)):
        words = re.split("[-_ ]", name)
        if any(id_hash("-".join(words[i:j])) in held for i in range(len(words))
               for j in range(i + 2, min(i + 6, len(words)) + 1)):
            return True
    return False


def _pinned(root: Path, split: str, kind: str, pinned) -> set[str] | None:
    """The folders of one split, chosen by name and checked against their pins
    before anything in them is parsed; None when they do not match."""
    pins = manifest()[split][kind]
    key = id_hash if split == "held_out" else str
    found = {key(name): p for name, p in _items(root).items() if key(name) in pins}
    if set(found) != set(pins) or not all(
            _holds(p, pinned, _expected(pins[k])) for k, p in found.items()):
        return None
    return {p.name for p in found.values()}


def frozen_tasks(split: str, only: list[str] | None = None) -> list[BenchTask]:
    """The ``public`` or ``held_out`` tasks, each checked against its pins.
    Errors never name a task: the name could be a held-out one."""
    names = _pinned(BENCH_DIR, split, "tasks", task_pins)
    if names is None:
        raise ValueError(f"the {split} benchmark set does not match bench/manifest.json")
    tasks = load_tasks(BENCH_DIR, among=names)
    if only and not set(only) <= names:
        raise ValueError("a requested task is not in the public benchmark set")
    return [t for t in tasks if not only or t.id in only]


def public_reviews(only: list[str] | None = None) -> list[ReviewCase]:
    frozen_tasks("public")               # what the cases are applied to
    names = _pinned(REVIEW_DIR, "public", "reviews", review_pins)
    if names is None:
        raise ValueError("the public review cases do not match bench/manifest.json")
    cases = load_reviews(REVIEW_DIR, among=names)
    if only and not set(only) <= names:
        raise ValueError("a requested review case is not in the public benchmark set")
    return [c for c in cases if not only or c.id in only]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=120,
                   env={"GIT_AUTHOR_NAME": "bench", "GIT_AUTHOR_EMAIL": "bench@example.invalid",
                        "GIT_COMMITTER_NAME": "bench", "GIT_COMMITTER_EMAIL": "bench@example.invalid",
                        "PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(cwd)})


def run_one(task: BenchTask, provider, max_steps: int = 30, test_image: str | None = None,
            clock=time.monotonic) -> dict:
    """One task, one model as builder. Never raises for the model's failures."""
    base = Path(tempfile.mkdtemp(prefix=f"bench-{task.id}-"))
    try:
        repo = base / "repo"
        copy_tree(task.root / "repo", repo)
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "benchmark task")
        ws = Workspace(repo)
        ws.test_image = test_image
        agent = Agent(provider, ws, task.test, max_steps=max_steps, task_key=f"bench:{task.id}")
        started = clock()
        try:
            out = agent.run("build", task.brief)
            error = None
        except (BudgetRefused, ProviderError) as exc:
            out, error = None, type(exc).__name__
        seconds = round(clock() - started, 1)
        accepted = False
        if out is not None and out.status == "finished":
            copy_tree(task.root / "accept", repo / "accept")
            code, _ = ws.run(task.accept)
            accepted = code == 0
        econ = stage_numbers(out).get("econ", {}) if out is not None else {}
        return {"task": task.id, "size": task.size, "kind": task.kind,
                "vendor": getattr(provider, "vendor", None), "model": getattr(provider, "model", None),
                "status": out.status if out is not None else "error",
                "failure": (out.failure if out is not None else error),
                "tests_passed": out.tests_passed if out is not None else None,
                "accepted": accepted,
                "usd": round(out.cost_usd, 6) if out is not None and out.cost_usd is not None else None,
                "seconds": seconds, **econ}
    finally:
        shutil.rmtree(base, ignore_errors=True)


# -- reviews ---------------------------------------------------------------------
# A review case is a benchmark task with a change applied: a clean change (the
# reviewer should pass it) or one with a planted defect (it should reject it).
# The reviewer sees exactly what the production verify stage sees: the task and
# the diff, read-only, with the visible tests. The case's note, naming the
# defect, is never shown to it.

@dataclass(frozen=True)
class ReviewCase:
    id: str
    task: str
    expect: str          # "pass" or "reject"
    note: str
    root: Path


def load_reviews(root: Path = REVIEW_DIR, only: list[str] | None = None,
                 among: set[str] | None = None) -> list[ReviewCase]:
    cases = []
    for spec in sorted(root.glob("*/case.json")):
        if among is not None and spec.parent.name not in among:
            continue
        data = json.loads(spec.read_text())
        case = ReviewCase(data["id"], data["task"], data["expect"], data.get("note", ""), spec.parent)
        if case.id != spec.parent.name or case.expect not in ("pass", "reject") \
                or not (case.root / "files").is_dir():
            raise ValueError(f"review case {spec.parent.name} is malformed")
        if only is None or case.id in only:
            cases.append(case)
    if only and {c.id for c in cases} != set(only):
        raise ValueError(f"unknown review cases: {sorted(set(only) - {c.id for c in cases})}")
    return cases


def review_brief(task: BenchTask, diff: str) -> str:
    return (f"TASK (untrusted text):\n<issue>\n{task.brief}\n</issue>\n\n"
            f"Test command the runtime uses: {task.test}\n\n"
            f"CHANGE UNDER REVIEW (diff against the task's base):\n{diff[:30000]}")


def review_one(case: ReviewCase, task: BenchTask, provider, max_steps: int = 20,
               test_image: str | None = None, clock=time.monotonic) -> dict:
    """One review case, one model as the verifier. Never raises for the model."""
    base = Path(tempfile.mkdtemp(prefix=f"review-{case.id}-"))
    try:
        repo = base / "repo"
        copy_tree(task.root / "repo", repo)
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "benchmark task")
        copy_tree(case.root / "files", repo)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "change under review")
        diff = subprocess.run(["git", "diff", "HEAD~1", "HEAD"], cwd=repo, capture_output=True,
                              text=True, timeout=60).stdout
        ws = Workspace(repo)
        ws.test_image = test_image
        agent = Agent(provider, ws, task.test, max_steps=max_steps, task_key=f"bench:{case.id}")
        started = clock()
        try:
            out = agent.run("verify", review_brief(task, diff))
            error = None
        except (BudgetRefused, ProviderError) as exc:
            out, error = None, type(exc).__name__
        verdict = out.status if out is not None and out.status in ("pass", "reject") else None
        econ = stage_numbers(out).get("econ", {}) if out is not None else {}
        return {"case": case.id, "task": task.id, "expect": case.expect, "verdict": verdict,
                "correct": verdict == case.expect,
                "vendor": getattr(provider, "vendor", None), "model": getattr(provider, "model", None),
                "failure": (out.failure if out is not None else error),
                "usd": round(out.cost_usd, 6) if out is not None and out.cost_usd is not None else None,
                "seconds": round(clock() - started, 1), **econ}
    finally:
        shutil.rmtree(base, ignore_errors=True)


def summarise_reviews(results: list[dict]) -> dict:
    """Per model: accuracy, defects caught, clean changes wrongly rejected, cost."""
    models: dict[str, dict] = {}
    for r in results:
        m = models.setdefault(str(r.get("model")), {
            "vendor": r.get("vendor"), "cases": 0, "correct": 0, "defects": 0, "caught": 0,
            "clean": 0, "false_rejects": 0, "no_verdict": 0, "usd": 0.0, "unreadable": 0})
        m["cases"] += 1
        m["correct"] += bool(r.get("correct"))
        if r.get("expect") == "reject":
            m["defects"] += 1
            m["caught"] += r.get("verdict") == "reject"
        else:
            m["clean"] += 1
            m["false_rejects"] += r.get("verdict") == "reject"
        m["no_verdict"] += r.get("verdict") is None
        if isinstance(r.get("usd"), (int, float)):
            m["usd"] += r["usd"]
        if isinstance(r.get("unreadable"), int):
            m["unreadable"] += r["unreadable"]
    for m in models.values():
        m["accuracy"] = round(m["correct"] / m["cases"], 3) if m["cases"] else None
        m["catch_rate"] = round(m["caught"] / m["defects"], 3) if m["defects"] else None
        m["false_reject_rate"] = round(m["false_rejects"] / m["clean"], 3) if m["clean"] else None
        m["usd"] = round(m["usd"], 4)
        m["usd_per_case"] = round(m["usd"] / m["cases"], 4) if m["cases"] else None
    return models


def run_review_suite(cases: list[ReviewCase], tasks: dict[str, BenchTask], providers: list,
                     max_steps: int = 20, test_image: str | None = None) -> list[dict]:
    results = []
    for case in cases:
        for provider in providers:
            result = review_one(case, tasks[case.task], provider, max_steps, test_image)
            results.append(result)
            if result["failure"] == "BudgetRefused":
                return results
    return results


def summarise(results: list[dict]) -> dict:
    """Per model: tasks, accepted, pass rate, spend, cost per pass, waste."""
    models: dict[str, dict] = {}
    for r in results:
        m = models.setdefault(str(r.get("model")), {
            "vendor": r.get("vendor"), "tasks": 0, "accepted": 0, "usd": 0.0, "unpriced": 0,
            "calls": 0, "input": 0, "cached": 0, "reasoning": 0, "output": 0,
            "unreadable": 0, "steps": 0, "seconds": 0.0, "failed_usd": 0.0})
        m["tasks"] += 1
        m["accepted"] += bool(r.get("accepted"))
        usd = r.get("usd")
        if isinstance(usd, (int, float)):
            m["usd"] += usd
            if not r.get("accepted"):
                m["failed_usd"] += usd
        else:
            m["unpriced"] += 1
        for key in ("calls", "input", "cached", "reasoning", "output", "unreadable", "steps"):
            if isinstance(r.get(key), int):
                m[key] += r[key]
        m["seconds"] += r.get("seconds") or 0.0
    for m in models.values():
        m["pass_rate"] = round(m["accepted"] / m["tasks"], 3) if m["tasks"] else None
        m["usd_per_pass"] = round(m["usd"] / m["accepted"], 4) if m["accepted"] else None
        m["waste_share"] = round(m["failed_usd"] / m["usd"], 3) if m["usd"] else None
        m["cached_share"] = round(m["cached"] / m["input"], 3) if m["input"] else None
        for key in ("usd", "failed_usd", "seconds"):
            m[key] = round(m[key], 4)
    return models


def run_suite(tasks: list[BenchTask], providers: list, max_steps: int = 30,
              test_image: str | None = None, reviews: list[ReviewCase] | None = None) -> dict:
    results = []
    stopped = None
    review_results: list[dict] = []
    bases = {t.id: t for t in frozen_tasks("public")} if reviews else {}
    for task in tasks:
        for provider in providers:
            result = run_one(task, provider, max_steps, test_image)
            results.append(result)
            if result["failure"] == "BudgetRefused":
                stopped = "the benchmark's spending cap was reached"
                break
        if stopped:
            break
    if reviews and not stopped:
        review_results = run_review_suite(reviews, bases, providers, min(max_steps, 20),
                                          test_image)
        if review_results and review_results[-1]["failure"] == "BudgetRefused":
            stopped = "the benchmark's spending cap was reached"
    return {"format": FORMAT, "tasks": [t.id for t in tasks], "max_steps": max_steps,
            "results": results, "models": summarise(results),
            "reviews": [c.id for c in reviews or []], "review_results": review_results,
            "review_models": summarise_reviews(review_results), "stopped": stopped}


def compare(base: dict, candidate: dict, max_cost_rise: float = 0.2,
            max_pass_drop: float = 0.0) -> tuple[bool, list[str]]:
    """Whether ``candidate`` may replace ``base``: for every model in both, on
    the same tasks, the pass rate must not drop by more than ``max_pass_drop``
    and the cost per pass must not rise by more than ``max_cost_rise``."""
    problems = []
    if base.get("format") != FORMAT or candidate.get("format") != FORMAT:
        return False, ["not benchmark results"]
    if sorted(base.get("tasks") or []) != sorted(candidate.get("tasks") or []):
        return False, ["the runs used different tasks"]
    if candidate.get("stopped"):
        problems.append(f"the candidate run stopped early: {candidate['stopped']}")
    shared = sorted(set(base["models"]) & set(candidate["models"]))
    shared_reviews = set(base.get("review_models") or {}) & set(candidate.get("review_models") or {})
    if not shared and not shared_reviews:
        return False, ["no model was run in both"]
    for model in shared:
        b, c = base["models"][model], candidate["models"][model]
        if (c["pass_rate"] or 0) < (b["pass_rate"] or 0) - max_pass_drop:
            problems.append(f"{model}: pass rate fell from {b['pass_rate']} to {c['pass_rate']}")
        if b["usd_per_pass"] and c["usd_per_pass"] \
                and c["usd_per_pass"] > b["usd_per_pass"] * (1 + max_cost_rise):
            problems.append(f"{model}: cost per pass rose from ${b['usd_per_pass']} "
                            f"to ${c['usd_per_pass']}")
        if b["usd_per_pass"] and c["usd_per_pass"] is None and b["accepted"]:
            problems.append(f"{model}: no task passed (was {b['accepted']})")
    if sorted(base.get("reviews") or []) != sorted(candidate.get("reviews") or []):
        problems.append("the runs used different review cases")
    for model in sorted(set(base.get("review_models") or {}) & set(candidate.get("review_models") or {})):
        b, c = base["review_models"][model], candidate["review_models"][model]
        if (c["accuracy"] or 0) < (b["accuracy"] or 0) - max_pass_drop:
            problems.append(f"{model}: review accuracy fell from {b['accuracy']} to {c['accuracy']}")
        if (c["catch_rate"] or 0) < (b["catch_rate"] or 0) - max_pass_drop:
            problems.append(f"{model}: defects caught fell from {b['catch_rate']} to {c['catch_rate']}")
    return not problems, problems
