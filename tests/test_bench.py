"""The benchmark set: tasks are meaningful, the harness measures, the gate gates."""
import json
import shutil
from pathlib import Path
import subprocess
import sys

import pytest

from runtime import bench
from runtime.bench import copy_tree
from runtime.budget import BudgetRefused
from runtime.providers import Completion

PY = sys.executable

# Reference solutions live in tests/bench_solutions (never in bench/).
SOLUTIONS_DIR = Path(__file__).parent / "bench_solutions"


def _solution(task_id):
    """A task's reference solution: its files, by path in the task's repo."""
    root = SOLUTIONS_DIR / task_id
    # Source files only: CI's earlier tests may leave __pycache__ beside them.
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"}


SOLUTIONS = {d.name: _solution(d.name) for d in sorted(SOLUTIONS_DIR.iterdir()) if d.is_dir()}


def _accept(task, files, hidden=True):
    """Run a task's hidden (or visible) tests against its repo with ``files`` applied."""
    import tempfile
    from pathlib import Path
    tmp = Path(tempfile.mkdtemp())
    try:
        repo = tmp / "repo"
        copy_tree(task.root / "repo", repo)
        for path, content in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(content)
        if hidden:
            copy_tree(task.root / "accept", repo / "accept")
        command = task.accept if hidden else task.test
        return subprocess.run(command.replace("python", PY, 1), shell=True, cwd=repo,
                              capture_output=True, timeout=120).returncode
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(scope="module")
def tasks():
    return {t.id: t for t in bench.load_tasks()}


def test_every_task_is_meaningful(tasks):
    assert set(tasks) == set(SOLUTIONS)
    for task_id, task in tasks.items():
        assert _accept(task, {}) != 0, f"{task_id}: the untouched repo already passes"
        assert _accept(task, SOLUTIONS[task_id]) == 0, f"{task_id}: the reference fails"
        assert _accept(task, SOLUTIONS[task_id], hidden=False) == 0, \
            f"{task_id}: the reference fails the visible tests"


def test_unknown_or_malformed_tasks_are_refused(tmp_path, tasks):
    with pytest.raises(ValueError, match="unknown"):
        bench.load_tasks(only=["nope"])
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "task.json").write_text(json.dumps(
        {"id": "x", "brief": "b", "test": "t", "accept": "a"}))
    with pytest.raises(ValueError, match="malformed"):
        bench.load_tasks(tmp_path)


class Scripted:
    """A model that replies with these actions, one per call."""

    def __init__(self, vendor, actions, usd=0.01):
        self.name, self.vendor, self.model = "fake", vendor, f"{vendor}/model-x"
        self.actions, self.calls, self.usd = list(actions), 0, usd

    def chat(self, system, messages, max_tokens, task):
        action = self.actions[min(self.calls, len(self.actions) - 1)]
        self.calls += 1
        if isinstance(action, Exception):
            raise action
        text = action if isinstance(action, str) else json.dumps(action)
        return Completion("fake", self.vendor, self.model, text, 1000, 50, self.usd,
                          usage={"prompt_tokens_details": {"cached_tokens": 600}})


def solve(task_id, test=True):
    acts = [{"action": "write", "path": p, "content": c} for p, c in SOLUTIONS[task_id].items()]
    return acts + ([{"action": "run_tests"}] if test else []) + [{"action": "finish", "summary": "Done"}]


@pytest.fixture
def python_tests():
    """The fixture commands say ``python``; use this interpreter."""
    original = bench.load_tasks

    def load(*a, **k):
        return [bench.BenchTask(t.id, t.size, t.kind, t.brief, t.test.replace("python", PY, 1),
                                t.accept.replace("python", PY, 1), t.root) for t in original(*a, **k)]
    return load


def test_a_model_that_solves_the_task_is_accepted(python_tests):
    task = next(t for t in python_tests() if t.id == "feature-money")
    r = bench.run_one(task, Scripted("openai", solve("feature-money")), max_steps=10)
    assert r["accepted"] is True and r["status"] == "finished" and r["tests_passed"] is True
    assert r["calls"] == 3 and r["cached"] == 1800 and r["usd"] == pytest.approx(0.03)
    assert r["model"] == "openai/model-x" and r["unreadable"] == 0


def test_hidden_tests_catch_a_wrong_solution(python_tests):
    task = next(t for t in python_tests() if t.id == "feature-money")
    wrong = [{"action": "write", "path": "ledgerbench/money.py",
              "content": "def add(a, b):\n    return a + b\n\n\ndef format_gbp(p):\n    return f'£{p/100:.2f}'\n"},
             {"action": "run_tests"}, {"action": "finish", "summary": "Done"}]
    r = bench.run_one(task, Scripted("google", wrong), max_steps=10)
    assert r["status"] == "finished" and r["accepted"] is False


def test_a_broken_model_is_measured_not_fatal(python_tests):
    task = next(t for t in python_tests() if t.id == "fix-paging")
    r = bench.run_one(task, Scripted("google", [""]), max_steps=10)
    assert r["accepted"] is False and r["failure"].startswith("the model kept sending empty")
    assert r["unreadable"] >= 4


def test_the_spending_cap_stops_the_suite(python_tests):
    tasks = python_tests()
    broke = Scripted("anthropic", [BudgetRefused("total budget exhausted")])
    report = bench.run_suite(tasks, [broke, Scripted("openai", [""])], max_steps=5)
    assert report["stopped"] and len(report["results"]) == 1
    assert report["results"][0]["status"] == "error"


def _run(pass_rate_tasks, usd):
    results = [{"task": f"t{i}", "model": "m", "vendor": "v", "accepted": ok, "usd": usd,
                "calls": 1, "steps": 1} for i, ok in enumerate(pass_rate_tasks)]
    return {"format": bench.FORMAT, "tasks": [r["task"] for r in results], "results": results,
            "models": bench.summarise(results), "stopped": None}


def test_summary_and_gate():
    base = _run([True, True, False, True], 0.5)
    m = base["models"]["m"]
    assert m["pass_rate"] == 0.75 and m["usd_per_pass"] == pytest.approx(0.6667, abs=1e-3)
    assert m["waste_share"] == 0.25
    assert bench.compare(base, _run([True, True, False, True], 0.55)) == (True, [])
    ok, why = bench.compare(base, _run([True, False, False, True], 0.5))
    assert not ok and "pass rate fell" in why[0]
    ok, why = bench.compare(base, _run([True, True, False, True], 0.7))
    assert not ok and "cost per pass rose" in why[0]
    ok, why = bench.compare(base, {**_run([True], 0.5)})
    assert not ok and "different tasks" in why[0]
    assert bench.compare(base, {"format": "x"}) == (False, ["not benchmark results"])


PLAUSIBLE_BUT_WRONG = {
    # Decimal, no floats, but rounds once on the invoice total, banker's style.
    "vat-rounding": {"books/vat.py": '''from decimal import ROUND_HALF_EVEN, Decimal


def invoice_vat(lines, rate):
    r = Decimal(rate)
    if not 0 <= r <= 1 or any(type(n) is not int for n in lines):
        raise ValueError("bad input")
    return int((Decimal(sum(lines)) * r).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
'''},
    # Validates each line as it posts it, so a bad later line leaves earlier ones posted.
    "ledger-post": {"books/ledger.py": '''from .errors import BadLine, EmptyJournal, Unbalanced, UnknownAccount


class Ledger:
    def __init__(self, chart):
        self.chart, self.b = dict(chart), {c: 0 for c in chart}

    def post(self, lines):
        if len(lines) < 2:
            raise EmptyJournal()
        if sum(d for _, d, _ in lines) != sum(c for _, _, c in lines):
            raise Unbalanced()
        for code, d, c in lines:
            if code not in self.chart:
                raise UnknownAccount(code)
            if type(d) is not int or type(c) is not int or d < 0 or c < 0 or (d > 0) == (c > 0):
                raise BadLine(code)
            self.b[code] += d - c

    def balance(self, code):
        return self.b.get(code, 0)

    def trial_balance(self):
        return dict(self.b)
'''},
}


@pytest.mark.parametrize("task_id", sorted(PLAUSIBLE_BUT_WRONG))
def test_hidden_tests_catch_plausible_mistakes(tasks, task_id):
    task = tasks[task_id]
    assert _accept(task, PLAUSIBLE_BUT_WRONG[task_id], hidden=False) == 0  # visible tests pass
    assert _accept(task, PLAUSIBLE_BUT_WRONG[task_id]) != 0                # hidden tests do not


# -- review cases --------------------------------------------------------------

def _case_files(case):
    root = case.root / "files"
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*")) if p.is_file()}


def test_every_review_case_is_what_it_claims(tasks):
    cases = bench.load_reviews()
    assert len(cases) == 8 and {c.expect for c in cases} == {"pass", "reject"}
    for case in cases:
        files = _case_files(case)
        assert _accept(tasks[case.task], files, hidden=False) == 0, \
            f"{case.id}: the visible tests should not give the answer away"
        hidden = _accept(tasks[case.task], files)
        if case.expect == "reject":
            assert hidden != 0, f"{case.id}: the planted defect is not a real defect"
        else:
            assert hidden == 0, f"{case.id}: the clean change is not clean"


class Reviewer(Scripted):
    """Records everything the model is shown."""

    def __init__(self, vendor, actions):
        super().__init__(vendor, actions)
        self.seen = []

    def chat(self, system, messages, max_tokens, task):
        self.seen.append(system + "".join(str(m["content"]) for m in messages))
        return super().chat(system, messages, max_tokens, task)


def _python(case_tasks):
    return {t.id: bench.BenchTask(t.id, t.size, t.kind, t.brief, t.test.replace("python", PY, 1),
                                  t.accept.replace("python", PY, 1), t.root) for t in case_tasks}


def test_a_reviewer_that_rejects_the_defect_is_correct(tasks):
    case = next(c for c in bench.load_reviews() if c.id == "feature-money-sign")
    task = _python([tasks["feature-money"]])["feature-money"]
    model = Reviewer("google", [{"action": "run_tests"},
                                {"action": "verdict", "verdict": "reject",
                                 "summary": "negative amounts put the sign after the pound sign"}])
    r = bench.review_one(case, task, model, max_steps=5)
    assert r["verdict"] == "reject" and r["correct"] is True and r["expect"] == "reject"
    shown = "\n".join(model.seen)
    assert "CHANGE UNDER REVIEW" in shown and "format_gbp" in shown
    assert case.note not in shown                     # the defect is never named to the model


def test_passing_a_clean_change_is_correct_and_passing_a_defect_is_a_miss(tasks):
    task = _python([tasks["feature-money"]])["feature-money"]
    cases = {c.id: c for c in bench.load_reviews()}
    approve = [{"action": "run_tests"}, {"action": "verdict", "verdict": "pass", "summary": "fine"}]
    clean = bench.review_one(cases["feature-money-clean"], task, Reviewer("openai", approve), 5)
    assert clean["verdict"] == "pass" and clean["correct"] is True
    # The defect passes the visible tests, so a reviewer that only runs them misses it.
    missed = bench.review_one(cases["feature-money-sign"], task, Reviewer("openai", approve), 5)
    assert missed["verdict"] == "pass" and missed["correct"] is False


def test_review_summary_and_gate():
    def run(verdicts):
        results = [{"case": f"c{i}", "model": "m", "vendor": "v", "expect": e, "verdict": v,
                    "correct": e == v, "usd": 0.1}
                   for i, (e, v) in enumerate(verdicts)]
        return {"format": bench.FORMAT, "tasks": [], "results": [], "models": {},
                "reviews": [r["case"] for r in results], "review_results": results,
                "review_models": bench.summarise_reviews(results), "stopped": None}
    base = run([("reject", "reject"), ("reject", "reject"), ("pass", "pass"), ("pass", "reject")])
    m = base["review_models"]["m"]
    assert m["accuracy"] == 0.75 and m["catch_rate"] == 1.0 and m["false_reject_rate"] == 0.5
    assert m["usd_per_case"] == 0.1
    assert bench.compare(base, base) == (True, [])
    worse = run([("reject", "pass"), ("reject", "reject"), ("pass", "pass"), ("pass", "reject")])
    ok, why = bench.compare(base, worse)
    assert not ok and any("review accuracy fell" in w for w in why)
    assert any("defects caught fell" in w for w in why)


def test_paid_run_has_no_hard_coded_dollar_ceiling(monkeypatch, capsys, tmp_path):
    """QA on #147: the operator sets --max-usd; only non-positive or non-finite
    amounts are refused. (The OpenRouter key's own limit still applies.)"""
    monkeypatch.chdir(tmp_path)   # the default state file; the checkout can be read-only
    import json as _json
    from runtime.__main__ import main
    for bad in ("0", "-1", "nan", "inf"):
        assert main(["bench", "run", "--paid", "--max-usd", bad]) == 2
        assert "positive" in _json.loads(capsys.readouterr().out)["error"]
    import runtime.pilot_spend as ps
    from runtime.providers import ProviderError

    def stop(*_a, **_k):
        raise ProviderError("stopped before any call")
    monkeypatch.setattr(ps, "pilot_providers", stop)
    assert main(["bench", "run", "--paid", "--max-usd", "750"]) == 2
    assert "stopped before any call" in capsys.readouterr().out   # 750 passed the check



def test_tasks_copied_from_a_read_only_checkout_can_be_changed(tmp_path):
    """Agents run this suite on a read-only checkout. On 20 Dec 2026 every
    benchmark test failed there (copies kept the read-only permissions), so
    every agent build of this repository failed its tests (#172)."""
    import os
    import stat
    task = bench.load_tasks()[0]
    source = tmp_path / "checkout"
    shutil.copytree(task.root, source)
    for path in (source, *source.rglob("*")):
        path.chmod(0o555 if path.is_dir() else 0o444)
    try:
        repo = tmp_path / "work" / "repo"
        copy_tree(source / "repo", repo)
        copy_tree(source / "accept", repo / "accept")
        for path in (repo, *repo.rglob("*")):
            assert path.stat().st_mode & stat.S_IWUSR, path
        (repo / "new.txt").write_text("x")
        bench._git(repo, "init", "-q")
        bench._git(repo, "add", "-A")
        bench._git(repo, "commit", "-qm", "ok")
    finally:
        for path in (source, *source.rglob("*")):
            path.chmod(0o755 if path.is_dir() else 0o644)
    assert os.access(repo / "new.txt", os.W_OK)


def test_bench_copies_task_files_only_through_copy_tree():
    """A plain shutil.copytree would bring the read-only failure back."""
    from pathlib import Path
    source = Path(bench.__file__).read_text()
    body = source.split("def copy_tree", 1)[1].split("\ndef ", 1)[0]
    assert source.count("shutil.copytree(") == body.count("shutil.copytree(") == 1
