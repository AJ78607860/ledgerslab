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

import json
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
FORMAT = "ledgerslab-bench-v1"


@dataclass(frozen=True)
class BenchTask:
    id: str
    size: str
    kind: str
    brief: str
    test: str
    accept: str
    root: Path


def load_tasks(root: Path = BENCH_DIR, only: list[str] | None = None) -> list[BenchTask]:
    tasks = []
    for spec in sorted(root.glob("*/task.json")):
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
        shutil.copytree(task.root / "repo", repo)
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
            shutil.copytree(task.root / "accept", repo / "accept", dirs_exist_ok=True)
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
              test_image: str | None = None) -> dict:
    results = []
    stopped = None
    for task in tasks:
        for provider in providers:
            result = run_one(task, provider, max_steps, test_image)
            results.append(result)
            if result["failure"] == "BudgetRefused":
                stopped = "the benchmark's spending cap was reached"
                break
        if stopped:
            break
    return {"format": FORMAT, "tasks": [t.id for t in tasks], "max_steps": max_steps,
            "results": results, "models": summarise(results), "stopped": stopped}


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
    if not shared:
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
    return not problems, problems
