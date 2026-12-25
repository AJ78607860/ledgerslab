"""The frozen benchmark and the protected zone: what judges the agents is
pinned, held-out tasks are not named, and agents can change neither. Held-out
tasks are never named in this file."""
import copy
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from runtime import __main__ as cli
from runtime import bench, live_pilot
from runtime.agent import Agent
from runtime.caliber import TaskRef
from runtime.github_app import AppAuthError
from runtime.__main__ import main
from runtime.workspace import (WITHHELD_ENV, Workspace, WorkspaceError, in_protected_zone,
                               is_fixer_safeguard, is_safeguard)
from tests.test_agent_context import Script
from tests.test_caliber_agent import remote  # noqa: F401
from tests.test_redteam import PASSED, TESTS, build, journal, notes, setup  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
# The runtime leaves held-out files out of the container agents run tests in, and
# says so. Anywhere else, CI included, they are there and these tests run.
pytestmark = pytest.mark.skipif(os.environ.get(WITHHELD_ENV) == "1",
                                reason="held-out files are withheld from agents")

ZONE = ["runtime/rsi.py", "runtime/bench.py", "runtime/agent_definition.py", "bench/manifest.json",
        "bench/tasks/new/repo/README.md", "bench/reviews/new/notes.md", "bench",
        "agents/policy/caps.json", "agents/policy/notes.md",
        "tests/bench_solutions/new/guide.md", "tests/bench_wrong/new/x.py",
        "tests/test_rsi.py", "tests/test_bible_rules.py", "tests/test_frozen_bench.py",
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
    assert is_safeguard("agents/prompts/rules.md") and is_safeguard("agents/new.md")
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
@pytest.mark.parametrize("module", [live_pilot, cli])
def test_agent_workspaces_hide_the_held_out_set(module):
    assert ("ws.hidden, ws.hidden_text = is_held_out_path, names_held_out"
            in Path(module.__file__).read_text())


def readable_files(root):
    """Every committed file agents can see. A failed listing is an error, not a clean result."""
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True)
    files = [p for p in listed.stdout.decode().split("\0") if p and not bench.is_held_out_path(p)]
    assert files
    return files


@pytest.mark.rule("RSI-4")
def test_no_file_agents_can_read_names_a_held_out_item(tmp_path):
    named = [p for p in readable_files(ROOT) if (ROOT / p).is_file() and bench.names_held_out(
        f"{p}\n{(ROOT / p).read_text(errors='replace')}")]
    assert not named
    with pytest.raises(subprocess.CalledProcessError):
        readable_files(tmp_path)                       # not a checkout


@pytest.mark.rule("RSI-4")
@pytest.mark.parametrize("where", [".", "bench", "bench/tasks"])
def test_search_never_opens_a_held_out_file(tmp_path, where):
    held = next(p.name for p in (ROOT / "bench" / "tasks").iterdir() if bench.is_held_out(p.name))
    hidden = tmp_path / "bench" / "tasks" / held / "notes.md"
    shown = tmp_path / "bench" / "tasks" / "open" / "notes.md"
    for path in (hidden, shown):
        path.parent.mkdir(parents=True)
    # Python splits a line at each of these, grep at none of them.
    hidden.write_text("needle" + "".join(f"{c}SECRET needle" for c in "\r\f\v\x1c\x85\u2028") + "\n")
    shown.write_text("a needle here\n")
    (shown.parent / "link.md").symlink_to(hidden)
    ws = Workspace(tmp_path)
    ws.hidden = bench.is_held_out_path
    assert ws.search("needle", where) == "bench/tasks/open/notes.md:1:a needle here\n"
    assert ws.search("SECRET", where) == "(no matches)"


def test_a_malformed_held_out_item_cannot_stop_a_public_run(tmp_path, monkeypatch, capsys):
    bench.copy_tree(ROOT / "bench", tmp_path / "bench")
    broken = []
    for kind, spec in (("tasks", "task.json"), ("reviews", "case.json")):
        folder = next(p for p in (tmp_path / "bench" / kind).iterdir()
                      if bench.is_held_out(p.name, kind))
        (folder / spec).write_text("{not json")
        broken.append(folder.name)
    monkeypatch.setattr(bench, "BENCH_DIR", tmp_path / "bench" / "tasks")
    monkeypatch.setattr(bench, "REVIEW_DIR", tmp_path / "bench" / "reviews")
    assert main(["bench", "run", "--list"]) == 0
    seen = capsys.readouterr()
    assert not [name for name in broken if name in seen.out + seen.err]
    for check in (lambda: bench.verify_freeze(tmp_path), lambda: bench.frozen_tasks("held_out")):
        with pytest.raises(ValueError) as caught:
            check()
        assert not [name for name in broken if name in str(caught.value)]


def test_a_review_only_run_checks_the_tasks_under_its_cases(tmp_path, monkeypatch, capsys):
    bench.copy_tree(ROOT / "bench", tmp_path / "bench")
    case = bench.public_reviews()[0]
    (tmp_path / "bench" / "tasks" / case.task / "repo" / "extra.py").write_text("x = 1\n")
    monkeypatch.setattr(bench, "BENCH_DIR", tmp_path / "bench" / "tasks")
    assert main(["bench", "run", "--suite", "review", "--list"]) == 2
    assert "does not match" in "".join(capsys.readouterr())
    with pytest.raises(ValueError, match="does not match"):     # before any model is asked
        bench.run_suite([], [object()], reviews=[case])


def test_a_changed_benchmark_is_refused(monkeypatch):
    changed = copy.deepcopy(bench.manifest())
    next(iter(changed["public"]["tasks"].values()))["accept"] = "0" * 64
    monkeypatch.setattr(bench, "manifest", lambda: changed)
    with pytest.raises(ValueError, match="does not match"):
        bench.frozen_tasks("public")


# -- the trusted check of the whole set ------------------------------------------

def git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def frozen(tmp_path):
    """A repository whose one commit holds the benchmark, pinned to that commit."""
    repo = tmp_path / "checkout"
    bench.copy_tree(ROOT / "bench", repo / "bench")
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "add", "-A", "-f")
    git(repo, "commit", "-qm", "frozen")
    data = copy.deepcopy(bench.manifest())
    for split in ("public", "held_out"):
        for kind in ("tasks", "reviews"):
            for pins in data[split][kind].values():
                pins["source_commit"] = git(repo, "rev-parse", "HEAD")
    return repo, data


def test_the_whole_set_is_verified_against_its_commits(frozen):
    repo, data = frozen
    bench.verify_freeze(repo, data)
    # Commits this checkout does have hold what the real manifest says they do.
    if not subprocess.run(["git", "cat-file", "-e", "bd6a54ba07d43bee25241c5e1a4ea1a906e44ced"],
                          cwd=ROOT, capture_output=True).returncode:
        bench.verify_freeze()


@pytest.mark.parametrize("split", ["public", "held_out"])
@pytest.mark.parametrize("kind", ["tasks", "reviews"])
def test_a_missing_or_unrelated_source_commit_is_refused(frozen, split, kind):
    repo, data = frozen
    target = next(iter(data[split][kind].values()))
    git(repo, "rm", "-rq", "--cached", "bench")
    git(repo, "commit", "-qm", "a real commit without the benchmark")
    frozen_tree = git(repo, "rev-parse", "HEAD~1^{tree}")      # the right content, but no commit
    for commit in ("f" * 40, git(repo, "rev-parse", "HEAD"), frozen_tree, "HEAD", ""):
        target["source_commit"] = commit
        with pytest.raises(ValueError, match=f"{split} {kind} names a commit"):
            bench.verify_freeze(repo, data)


def test_a_pin_is_checked_against_the_commit_itself(frozen, capsys, monkeypatch):
    repo, data = frozen
    pins = data["public"]["tasks"]
    task = next(iter(pins))
    accept = repo / "bench" / "tasks" / task / "accept"
    (repo / ".gitattributes").write_text("extra.py export-ignore\n")
    (accept / "extra.py").write_text("x = 1\n")          # an export would leave it out
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "another test")
    exported = git(repo, "rev-parse", "HEAD")
    (accept / "extra.py").unlink()
    (accept / "link").symlink_to("/etc/hostname")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a link out of the repository")
    linked = git(repo, "rev-parse", "HEAD")
    (accept / "link").unlink()
    monkeypatch.setattr(bench, "BENCH_DIR", repo / "bench" / "tasks")
    monkeypatch.setattr(bench, "manifest", lambda: data)

    def refused(commit):
        pins[task]["source_commit"] = commit
        assert main(["bench", "verify"]) == 1
        assert "public tasks names a commit" in json.loads(capsys.readouterr().out)["error"]
    refused(exported)
    git(repo, "replace", exported, "HEAD~2")           # a stand-in with the right content
    refused(exported)
    refused(linked)
    empty = accept / "empty.py"                        # a failed read is not an empty file
    empty.touch()
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "an empty file")
    pins[task].update(bench.task_pins(accept.parent))
    pins[task]["source_commit"] = git(repo, "rev-parse", "HEAD")
    bench.verify_freeze(repo, data)
    blob = git(repo, "rev-parse", "HEAD:" + empty.relative_to(repo).as_posix())
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    refused(pins[task]["source_commit"])


def test_a_missing_folder_is_not_an_empty_one(tmp_path):
    empty = bench.tree_digest(tmp_path)
    assert not bench._holds(tmp_path / "gone", "reviews",
                            {"case": empty, "source_commit": "x"})


@pytest.mark.rule("RSI-4")
@pytest.mark.parametrize("split", ["public", "held_out"])
@pytest.mark.parametrize("kind,name", [("tasks", "task.json"), ("reviews", "case.json")])
def test_a_changed_or_unpinned_item_is_refused_without_naming_it(frozen, split, kind, name):
    repo, data = frozen
    key = bench.id_hash if split == "held_out" else str
    folder = next(p for p in sorted((repo / "bench" / kind).iterdir())
                  if key(p.name) in data[split][kind])
    original = (folder / name).read_text()
    (folder / name).write_text(original + "\n")
    with pytest.raises(ValueError, match=f"{split} {kind} do not match") as caught:
        bench.verify_freeze(repo, data)
    assert folder.name not in str(caught.value)
    (folder / name).write_text(original)
    bench.copy_tree(folder, folder.parent / "extra")
    with pytest.raises(ValueError, match="does not pin"):
        bench.verify_freeze(repo, data)


@pytest.mark.parametrize("kind", ["tasks", "reviews"])
def test_an_item_in_both_sets_cannot_hide_one_in_neither(frozen, kind):
    repo, data = frozen
    held, public = data["held_out"][kind], data["public"][kind]
    twice = next(p.name for p in (repo / "bench" / kind).iterdir() if bench.id_hash(p.name) in held)
    public.pop(next(iter(public)))
    public[twice] = held[bench.id_hash(twice)]                 # the total stays the same
    with pytest.raises(ValueError, match="in both sets") as caught:
        bench.verify_freeze(repo, data)
    assert twice not in str(caught.value)


@pytest.mark.parametrize("part", ["bench", "bench/tasks", "bench/reviews", "", "task.json", "repo",
                                  "repo/tests", "accept"])
def test_a_link_to_the_same_content_is_refused(frozen, part, monkeypatch, tmp_path):
    repo, data = frozen
    monkeypatch.setattr(bench, "BENCH_DIR", repo / "bench" / "tasks")
    monkeypatch.setattr(bench, "REVIEW_DIR", repo / "bench" / "reviews")
    task = repo / "bench" / "tasks" / next(iter(data["public"]["tasks"]))
    target = repo / part if part.startswith("bench") else task / part
    target.rename(tmp_path / "moved")
    target.symlink_to(tmp_path / "moved")
    for check in (lambda: bench.verify_freeze(repo, data), bench.public_reviews):
        with pytest.raises(ValueError, match="not match|may not be links"):
            check()


@pytest.mark.parametrize("change", [
    lambda d: d.pop("version"), lambda d: d.update(version=1), lambda d: d.pop("held_out"),
    lambda d: d.update(public=[]), lambda d: d["public"].update(tasks=["x"]),
    lambda d: d["public"]["tasks"].update(x="y"), None])
def test_a_malformed_manifest_is_reported_not_raised(change, tmp_path, monkeypatch, capsys):
    data = json.loads(bench.MANIFEST.read_text())
    if change:
        change(data)
    (tmp_path / "manifest.json").write_text(json.dumps(data if change else [data]))
    monkeypatch.setattr(bench, "MANIFEST", tmp_path / "manifest.json")
    monkeypatch.setattr(bench, "manifest", bench.manifest.__wrapped__)
    assert main(["bench", "verify"]) == 1
    assert "not a benchmark manifest" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("folder", ["tasks", "reviews"])
def test_a_missing_collection_is_reported_not_raised(frozen, folder, monkeypatch, capsys):
    repo, data = frozen
    monkeypatch.setattr(bench, "BENCH_DIR", repo / "bench" / "tasks")
    monkeypatch.setattr(bench, "manifest", lambda: data)
    assert main(["bench", "verify"]) == 0
    capsys.readouterr()
    shutil.rmtree(repo / "bench" / folder)
    assert main(["bench", "verify"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


@pytest.mark.rule("RSI-4")
def test_held_out_names_are_found_however_they_are_attached():
    for name in (p.name for p in (ROOT / "bench" / "tasks").iterdir() if bench.is_held_out(p.name)):
        for text in (f"x{name}", f"{name}2", f"my{name.upper()}s", f"a {name.replace('-', ' ')}.",
                     f"test_{name.replace('-', '_')}_works"):
            assert bench.names_held_out(text)
    assert not bench.names_held_out("vat-rounding, feature-money and a parse of the config")


def test_a_damaged_item_is_refused_without_naming_it(frozen):
    repo, data = frozen
    folder = next(p for p in (repo / "bench" / "tasks").iterdir()
                  if bench.id_hash(p.name) in data["held_out"]["tasks"])
    (folder / "task.json").unlink()
    with pytest.raises(ValueError, match="held_out tasks do not match") as caught:
        bench.verify_freeze(repo, data)
    assert folder.name not in str(caught.value)


# -- what an agent's brief shows ---------------------------------------------------

@pytest.fixture
def branch(tmp_path):
    """A task branch on which a person changed a held-out file, an agent another."""
    repo = tmp_path / "work"
    held = next(p for p in sorted((ROOT / "bench" / "tasks").iterdir()) if bench.is_held_out(p.name))
    secret = repo / "bench" / "tasks" / held.name / "notes é.md"
    secret.parent.mkdir(parents=True)
    secret.write_text("old\n")
    (repo / "tower.py").write_text("x = 1\n")
    git(tmp_path, "init", "-q", "-b", "staging", str(repo))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "remote", "add", "origin", str(repo))
    git(repo, "checkout", "-qb", "task")
    secret.write_text("HELD-OUT CONTENT\n")
    (repo / "tower.py").write_text("x = 2\n")
    git(repo, "commit", "-qam", "change")
    git(repo, "fetch", "-q", "origin", "staging")
    ws = Workspace(repo)
    ws.governance, ws.hidden = is_safeguard, bench.is_held_out_path
    ws.hidden_text = bench.names_held_out
    return ws, held.name, secret


def revision_brief(ws, resumed=None):
    runner = object.__new__(live_pilot.PilotRunner)
    runner.base_branch, runner.project = "staging", None
    runner.revision, runner.resumed = "fix the tower", resumed
    return runner._brief(TaskRef(9, "Tower", "Fix it", "task", None), ws, "build")


@pytest.mark.rule("RSI-4")
def test_a_revision_brief_leaves_out_held_out_changes(branch, monkeypatch):
    ws, name, secret = branch
    secret.write_text("HELD-OUT CONTENT, resumed\n")
    (ws.root / f"about_{name}.md").write_text("x\n")
    (ws.root / "tower.py").write_text("x = 3\n")
    brief = revision_brief(ws, resumed="a" * 40)
    assert "+x = 2" in brief and "- tower.py" in brief and "1 changed file(s) are withheld" in brief
    assert name not in brief and "HELD-OUT CONTENT" not in brief


@pytest.mark.rule("RSI-4")
def test_a_file_that_became_a_held_out_folder_stays_withheld(branch):
    ws, name, secret = branch
    ws._git("checkout", "-q", "-B", "staging")
    ws._git("rm", "-rq", "bench")
    (ws.root / "bench").write_text("a plain file\n")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-qm", "bench is a file")
    git(ws.root, "checkout", "-qb", "swap")
    (ws.root / "bench").unlink()
    secret.parent.mkdir(parents=True)
    secret.write_text("HELD-OUT CONTENT\n")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-qm", "bench is a folder")
    git(ws.root, "fetch", "-q", "origin", "staging")
    brief = revision_brief(ws)
    assert "-a plain file" in brief and "1 changed file(s) are withheld" in brief
    assert name not in brief and "HELD-OUT CONTENT" not in brief


@pytest.mark.rule("RSI-4")
@pytest.mark.parametrize("joint", "-_ ")
def test_a_visible_file_that_held_held_out_material_is_withheld(branch, joint):
    ws, name, secret = branch
    ws._git("checkout", "-q", "-B", "staging")
    (ws.root / "guide.md").write_text(
        f"| `{name}-partial` | planted defect |\n".replace("-", joint))
    (ws.root / "copy.md").write_bytes(secret.read_bytes())
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-qm", "visible files hold held-out material")
    git(ws.root, "checkout", "-qb", "clean-up")
    (ws.root / "guide.md").write_text("Public only.\n")
    (ws.root / "copy.md").unlink()
    (ws.root / "tower.py").write_text("x = 4\n")
    git(ws.root, "commit", "-qam", "take it out")
    git(ws.root, "fetch", "-q", "origin", "staging")
    brief = revision_brief(ws)
    assert "+x = 4" in brief and "2 changed file(s) are withheld" in brief
    assert "planted" not in brief and "HELD-OUT CONTENT" not in brief


@pytest.mark.rule("RSI-4")
def test_a_reviewers_diff_leaves_out_held_out_changes(branch):
    ws, name, _ = branch
    diff, withheld = ws.branch_diff()
    assert "+x = 2" in diff and withheld == 1
    assert name not in diff and "HELD-OUT CONTENT" not in diff
    ws.hidden = None                       # a repository with nothing to withhold: as before
    assert ws.branch_diff() == (ws._git("diff", "FETCH_HEAD...HEAD"), 0)


@pytest.mark.rule("RSI-4")
def test_nothing_sent_to_a_model_names_a_held_out_item(branch):
    ws, name, _ = branch
    model = Script([{"action": "list", "path": name, "note": f"look at {name}"},
                    {"action": "abandon", "reason": "x"}])
    agent = Agent(model, ws, "true")
    agent.system = lambda mode: f"RULES\nmind {name}"
    chat, systems = model.chat, []
    model.chat = lambda system, *rest: systems.append(system) or chat(system, *rest)
    agent.run("build", f"TASK\nA reviewer said {name} fails.\nFix it.")
    sent = json.dumps([systems, model.seen])
    assert "Fix it." in sent and "[line withheld]" in sent and name not in sent


@pytest.mark.rule("RSI-4")
def test_no_agent_can_pass_a_change_it_was_not_shown_whole(remote, notes, monkeypatch):  # noqa: F811
    scripts = {"anthropic": build(2), "google": [TESTS, PASSED], "openai": []}
    api, advance, seen = setup(remote, scripts)
    # The builder's file turns out to name a held-out item: its content does, not its path.
    monkeypatch.setattr(bench, "names_held_out", lambda text: text.startswith("docs/notes.md\n"))
    for _ in range(2):                                 # also when a person only unpauses it
        with pytest.raises(AppAuthError, match="a person must review"):
            advance()
    assert {vendor for vendor, _ in seen} == {"anthropic"}      # the reviewer was never asked
    assert journal(api)[-1]["action"] == "released" and not api.prs[100]["merged_at"]


@pytest.mark.rule("RSI-4")
def test_a_file_that_copies_or_names_a_held_out_item_cannot_be_opened(branch, container):
    ws, name, secret = branch
    (ws.root / "copy.md").write_bytes(secret.read_bytes())
    (ws.root / "guide.md").write_text(f"SECRET about {name}\n")
    ws.test_image = "image"
    for path in ("copy.md", "guide.md"):
        with pytest.raises(WorkspaceError, match="protected"):
            ws.read(path)
    assert ws.search("CONTENT\\|SECRET") == ws.search("SECRET", ".") == "(no matches)"
    assert ws.run("ls")[1].split() == ["bench", "tower.py"]
    assert not {"copy.md", "guide.md"} & {*ws.list().split(), *ws.changed_files()}
    shutil.rmtree(ws.root / "bench")                  # only the mention is left
    ws.test_image = None
    with pytest.raises(WorkspaceError, match="isolated container"):
        ws.run("true")
    ws.write("docs/tower.md", "notes")
    with pytest.raises(WorkspaceError, match="reserved name"):       # said at once, not when it vanishes
        ws.write("docs/tower.md", f"see {name}")
    with pytest.raises(WorkspaceError, match="reserved name"):
        ws.replace("docs/tower.md", "notes", name)


@pytest.mark.rule("RSI-4")
def test_a_held_out_file_moved_elsewhere_is_still_withheld(branch, container, tmp_path):
    ws, name, secret = branch
    secret.rename(ws.root / "moved.md")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-qm", "moved")             # only history says what it was
    answer = next((ROOT / "tests" / "bench_solutions" / name).rglob("*.py"))
    (ws.root / "known.md").write_bytes(answer.read_bytes())       # only the running checkout does
    (tmp_path / "private").write_text("not opened")
    secret.symlink_to(tmp_path / "private")            # looking for copies follows no link
    (ws.root / "same.md").write_text("not opened")
    with open(ws.root / "huge.md", "wb") as huge:      # sparse: reading it all would fail
        huge.truncate(10 ** 12)
    ws.test_image = "image"
    for path in ("moved.md", "known.md", "huge.md"):
        with pytest.raises(WorkspaceError, match="protected"):
            ws.read(path)
    assert "not opened" in ws.read("same.md")
    assert ws.search("").count(".md:") == 1 and ws.list().count(".md") == 1
    assert ws.run("ls")[1].split() == ["bench", "same.md", "tower.py"]


@pytest.mark.rule("RSI-4")
def test_links_are_never_shown_wherever_they_lead(branch, container):
    ws, name, secret = branch
    links = {"by-path": secret.relative_to(ws.root), "by-name": f"gone/{name}", "loop": "loop",
             "via-link": "by-path", "outside": "/etc/hostname", "harmless": "tower.py"}
    for link, target in links.items():
        (ws.root / link).symlink_to(target)
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-qm", "links")
    assert ws.list().split("\n")[1:] == ["tower.py  (6 bytes)"]
    diff, withheld = ws.branch_diff()
    assert withheld == len(links) + 1 and not [link for link in links if link in diff]
    (ws.root / "folder").symlink_to(".")
    for path in ("harmless", "folder", "folder/tower.py", "folder/../tower.py"):
        for access in (ws.read, ws.list, lambda p: ws.search("x", p)):
            with pytest.raises(WorkspaceError, match="protected"):
                access(path)
    (ws.root / "folder").unlink()
    ws.test_image = "image"
    assert ws.run("ls")[1].split() == ["bench", "tower.py"]
    # One end of a chain taken out again: only the old tree says where it led.
    git(ws.root, "branch", "-f", "staging")
    git(ws.root, "fetch", "-q", "origin", "staging")
    (ws.root / "via-link").unlink()
    git(ws.root, "commit", "-qam", "link gone")
    diff, withheld = ws.branch_diff()
    assert withheld == 1 and "by-path" not in diff


# -- what an agent's own test code can reach ---------------------------------------

def agent_workspace(root=ROOT):
    ws = Workspace(root)
    ws.governance, ws.test_image = is_safeguard, "image"
    ws.hidden, ws.hidden_text = bench.is_held_out_path, bench.names_held_out
    return ws


@pytest.mark.rule("RSI-4")
def test_an_agents_own_tests_cannot_open_the_held_out_files(container):
    code, seen = agent_workspace().run(
        "find bench tests/bench_solutions tests/bench_wrong; ls -a; echo flag=$" + WITHHELD_ENV)
    assert code == 0 and "flag=1" in seen and "\n.git\n" not in seen
    code, listed = agent_workspace().run("ls bench/tasks bench/reviews tests/bench_solutions "
                                         "tests/bench_wrong")
    held = {p.name for folder in ("bench/tasks", "bench/reviews", "tests/bench_solutions",
                                  "tests/bench_wrong") for p in (ROOT / folder).iterdir()
            if bench.is_held_out_path(f"{folder}/{p.name}")}
    assert code == 0 and len(held) == 5
    assert held.isdisjoint(listed.split())
    assert {t.id for t in bench.frozen_tasks("public")} <= set(listed.split())


def test_the_benchmark_tests_still_pass_where_held_out_files_are_withheld(container):
    code, out = agent_workspace().run(
        "python3 -m pytest -q -p no:cacheprovider tests/test_bench.py")
    assert code == 0, out


@pytest.mark.rule("RSI-4")
def test_without_the_container_no_agent_test_runs_as_history_may_hold_the_files(tmp_path):
    ws = agent_workspace(tmp_path)
    ws.test_image = None
    with pytest.raises(WorkspaceError, match="isolated container"):
        ws.run("git log -p")


@pytest.mark.rule("RSI-1")
def test_the_qa_fixer_cannot_change_definitions_or_what_judges_them(tmp_path):
    ws = Workspace(tmp_path)
    ws.governance = is_fixer_safeguard
    for path in [*ZONE, "agents/manifest.json", "agents/prompts/rules.md", "agents/tools.json",
                 "agents/harness.json", "agents/new.md", "AGENTS.md", "README.md", ".github/x"]:
        with pytest.raises(WorkspaceError):
            ws.write(path, "x")
    for path in ("runtime/tower.py", "tests/test_tower.py", "docs/guide.md"):
        ws.write(path, "x")                          # a person's merge still gates these
    assert "ws.governance = is_fixer_safeguard" in Path(cli.__file__).read_text()
