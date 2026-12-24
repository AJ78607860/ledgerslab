"""The frozen benchmark and the protected zone: what judges the agents is
pinned, held-out tasks are not named, and agents can change neither. Held-out
tasks are never named in this file."""
import copy
from pathlib import Path

import pytest

from runtime import bench, live_pilot
from runtime.__main__ import main
from runtime.workspace import Workspace, WorkspaceError, in_protected_zone, is_safeguard

ZONE = ["runtime/rsi.py", "runtime/bench.py", "runtime/agent_definition.py", "bench/manifest.json",
        "bench/tasks/new/repo/README.md", "bench/reviews/new/notes.md", "bench",
        "agents/policy/caps.json", "agents/policy/evaluation.json", "agents/policy/notes.md",
        "tests/bench_solutions/new/guide.md", "tests/test_rsi.py", "tests/test_bible_rules.py",
        "tests/test_frozen_bench.py",
        "docs/quadrahelm-rsi-bible.md"]


@pytest.mark.rule("RSI-1")
@pytest.mark.parametrize("path", ZONE)
def test_agents_cannot_write_what_judges_or_limits_them(tmp_path, path):
    assert in_protected_zone(path) and is_safeguard(path) and is_safeguard("/" + path + "/")
    ws = Workspace(tmp_path)
    ws.governance = is_safeguard
    with pytest.raises(WorkspaceError, match="safeguard"):
        ws.write(path, "x")


@pytest.mark.rule("RSI-1")
def test_an_ordinary_task_cannot_rewrite_the_prompts_either():
    assert is_safeguard("agents/prompts/rules.md") and is_safeguard("agents/README.md")
    assert not in_protected_zone("agents/prompts/rules.md")   # but an improvement may propose it
    assert not is_safeguard("docs/guide.md")


@pytest.mark.rule("RSI-4")
def test_the_manifest_names_public_tasks_and_only_hashes_held_out_ones():
    text = bench.MANIFEST.read_text()
    everything = {t.id for t in bench.load_tasks()}
    public = {t.id for t in bench.frozen_tasks("public")}
    hidden = {t.id for t in bench.frozen_tasks("held_out")}
    assert public and hidden and public | hidden == everything and not public & hidden
    assert not [i for i in hidden if i in text]
    assert set(bench.manifest()["held_out"]["tasks"]) == {bench.id_hash(i) for i in hidden}
    for case in bench.load_reviews():
        assert bench.is_held_out(case.id, "reviews") == (case.task in hidden)
        assert (case.id in text) == (case.task in public)


@pytest.mark.rule("RSI-4")
def test_the_public_benchmark_command_never_logs_a_held_out_id(capsys):
    hidden = bench.frozen_tasks("held_out")
    assert main(["bench", "run", "--list"]) == 0
    assert main(["bench", "run"]) == 2                          # prints what it would run
    assert main(["bench", "run", "--list", "--tasks", hidden[0].id]) == 2
    seen = capsys.readouterr()
    assert not [t.id for t in hidden if t.id in seen.out + seen.err]


@pytest.mark.rule("RSI-4")
def test_agents_working_here_cannot_see_held_out_tasks():
    ws = Workspace(bench.BENCH_DIR.parents[1])
    ws.hidden = bench.is_held_out_path
    for task in bench.frozen_tasks("held_out"):
        for path in (f"bench/tasks/{task.id}/task.json", f"tests/bench_solutions/{task.id}",
                     f"bench/reviews/../tasks/{task.id}/task.json"):
            with pytest.raises(WorkspaceError, match="protected"):
                ws.read(path)
        assert task.id not in ws.list("bench/tasks") + ws.list("tests/bench_solutions")
        found = ws.search('"brief"', "bench")
        assert "bench/tasks/" in found and f"/{task.id}/" not in found


@pytest.mark.rule("RSI-4")
def test_autonomous_workspaces_hide_the_held_out_set():
    source = Path(live_pilot.__file__).read_text()
    assert "ws.governance = is_safeguard" in source and "ws.hidden = is_held_out_path" in source


def test_a_changed_benchmark_is_refused(monkeypatch):
    changed = copy.deepcopy(bench.manifest())
    next(iter(changed["held_out"]["tasks"].values()))["accept"] = "0" * 64
    monkeypatch.setattr(bench, "manifest", lambda: changed)
    with pytest.raises(ValueError, match="does not match"):
        bench.frozen_tasks("held_out")
    assert bench.frozen_tasks("public")


def test_every_pin_names_the_commit_it_was_frozen_at():
    for split in ("public", "held_out"):
        for pins in bench.manifest()[split]["tasks"].values():
            assert set(pins) == {"source_commit", "brief", "repo", "tests", "accept"}
            assert len(pins["source_commit"]) == 40
