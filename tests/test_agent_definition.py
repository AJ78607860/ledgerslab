"""The versioned agent definition (agents/): same behaviour, strict loading."""
import dataclasses
import hashlib
import json

import pytest

from runtime import agent as agent_mod
from runtime import agent_definition as definition_mod
from runtime import peers, router
from runtime.agent import Agent
from runtime.bench import copy_tree
from runtime.agent_definition import (AGENTS_DIR, DefinitionError, at_commit, current, fill, git,
                                      load)

# One SHA-256 over the digests of all 17 prompts as the code built them before agents/
# existed (staging at 84b8c03). A version, once tagged, never changes: a new prompt is a new tag.
GOLDEN = {"agents-v1": "359cd0ab7704afc19c41ed1ff615a83b2f8b8a0b96419f798decf8ab8784515b"}
SETTINGS = {"agents-v1": "2784e1e25d8ba456540383ec05132aaba20dbff1d2297be2df0ff14905f8ad72"}


class Code:
    pilot_docs_only = False


class Docs:
    pilot_docs_only = True


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_moving_prompts_into_files_changed_no_prompt():
    prompts = [Agent(None, ws(), "t", max_steps=steps).system(mode)
               for mode in ("build", "improve", "verify", "redteam")
               for ws in (Code, Docs) for steps in (20, 40)] + [peers.REVIEW_SYSTEM]
    assert sha("".join(sha(p)[:16] for p in prompts)) == GOLDEN[current().version]


def test_the_running_version_has_its_recorded_settings():
    harness, routing = current().harness, current().routing
    assert sha(json.dumps([harness, routing], sort_keys=True)) == SETTINGS[current().version]
    agent = Agent(None, Code(), "t")
    assert agent.max_steps == harness["max_steps"] and agent.max_tokens == harness["max_tokens"]
    assert agent_mod.MAX_FREE_RETRIES == harness["max_free_retries"]
    assert router.EXPLORE_EVERY == routing["explore_every"] and router.WINDOW == routing["window"]


@pytest.mark.parametrize("command,setting", [
    ("agent", "max_steps"), ("dispatch --issue 1 --approved-digest x", "max_steps_pilot"),
    ("run --discover", "max_steps_autonomous"), ("worker --once", "max_steps_autonomous"),
    ("missions --discover", "max_steps_autonomous"), ("bench run --list", "max_steps"),
    ("run --discover --max-steps 7", None)])
def test_each_command_keeps_its_step_limit(command, setting, monkeypatch):
    from runtime import __main__ as cli
    seen, command = [], command.split()
    monkeypatch.setattr(cli, f"cmd_{command[0]}", lambda args: seen.append(args.max_steps) or 0)
    assert cli.main(["--state", ":memory:", *command]) == 0
    assert seen == [current().harness[setting] if setting else 7]


@pytest.fixture
def folder(tmp_path):
    copy_tree(AGENTS_DIR, tmp_path / "agents")
    return tmp_path / "agents"


def edit(folder, name, change):
    data = json.loads((folder / name).read_text())
    change(data)
    (folder / name).write_text(json.dumps(data))


def test_a_changed_file_changes_the_digest(folder):
    assert load(folder).digest == current().digest
    (folder / "prompts" / "rules.md").write_text("Be careful.\n")
    changed = load(folder)
    assert changed.digest != current().digest and changed.texts["rules"] == "Be careful."


@pytest.mark.rule("RSI-1")
@pytest.mark.parametrize("name,change", [
    ("harness.json", lambda d: d.update(max_steps_autonomous=41)),
    ("harness.json", lambda d: d.update(max_tokens=16_001)),
    ("harness.json", lambda d: d.update(max_steps=True)),
    ("harness.json", lambda d: d.update(weekly_usd=1000)),
    ("routing.json", lambda d: d.update(bench_share=float("nan"))),
    ("harness.json", lambda d: d.update(max_steps=10 ** 400)),
    ("routing.json", lambda d: d.update(bench_share=10 ** 400)),
    ("tools.json", lambda d: d["modes"]["verify"].append("write")),
    ("tools.json", lambda d: d["modes"]["build"].append("shell")),
    ("manifest.json", lambda d: d.update(version="latest"))])
def test_a_definition_cannot_loosen_its_own_limits(folder, name, change):
    edit(folder, name, change)
    # Raised caps in the proposed version itself make no difference.
    edit(folder, "policy/caps.json", lambda d: d["harness"].update(max_steps_autonomous=[1, 9999]))
    with pytest.raises(DefinitionError):
        load(folder)


def test_an_unknown_missing_or_unfillable_file_is_an_error(folder):
    for name, error in (("harness.json", "too large"), ("extra.json", "extra.json")):
        with open(folder / name, "ab") as file:
            file.truncate(10 ** 12)                    # sparse: reading it all would fail
        with pytest.raises(DefinitionError, match=error):
            load(folder)
    (folder / "harness.json").write_bytes((AGENTS_DIR / "harness.json").read_bytes())
    (folder / "extra.json").unlink()
    (folder / "prompts" / "protocol.md").write_text("Reply with JSON.\n")
    with pytest.raises(DefinitionError, match="protocol"):
        load(folder)
    (folder / "prompts" / "protocol.md").unlink()
    with pytest.raises(DefinitionError, match="protocol.md"):
        load(folder)


def commit_all(repo):
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")


def test_a_linked_file_is_refused_from_disk_and_from_git(folder, tmp_path):
    (folder / "prompts" / "rules.md").rename(tmp_path / "elsewhere.md")
    (folder / "prompts" / "rules.md").symlink_to(tmp_path / "elsewhere.md")
    commit_all(tmp_path)
    for read in (lambda: load(folder), lambda: at_commit(tmp_path, "HEAD")):
        with pytest.raises(DefinitionError, match="plain files"):
            read()
    (tmp_path / "link").symlink_to(AGENTS_DIR)
    with pytest.raises(DefinitionError, match="link"):
        load(tmp_path / "link")


def test_an_executable_file_loads_alike_from_disk_and_from_git(folder, tmp_path):
    (folder / "tools.json").chmod(0o755)
    commit_all(tmp_path)
    assert b"100755" in git(tmp_path, "ls-tree", "-r", "HEAD")
    assert load(folder) == at_commit(tmp_path, "HEAD") == current()


def test_a_committed_file_too_large_or_unknown_is_never_read(folder, tmp_path, monkeypatch):
    for name, error in (("extra.json", "extra.json"), ("harness.json", "too large")):
        (folder / name).write_text(" " * 50_000)
        commit_all(tmp_path)
        big = git(tmp_path, "rev-parse", f"HEAD:agents/{name}").decode().strip()
        read = []
        monkeypatch.setattr(definition_mod, "git", lambda *a: read.append(a) or git(*a))
        with pytest.raises(DefinitionError, match=error):
            at_commit(tmp_path, "HEAD")
        assert read and not [a for a in read if big in a]


def test_the_prompt_states_the_note_limit_in_force(folder):
    edit(folder, "harness.json", lambda d: d.update(max_note=250))
    assert '"note":"..." (at most 250 characters)' in load(folder).system("build", 30)


def test_a_tool_left_out_of_the_list_is_neither_offered_nor_run():
    from tests.test_agent_context import FakeWS, Script
    base = current()
    less = dataclasses.replace(base, modes={**base.modes, "build": ["read", "write"]})
    model = Script([{"action": "list"}, {"action": "abandon", "reason": "x"}])
    agent = Agent(model, FakeWS(), "pytest", definition=less)
    assert '{"action":"search"' not in agent.system("build")
    assert agent.run("build", "TASK").refused == {"unknown_action": 1}


def test_a_filled_value_is_never_expanded_again():
    assert fill("{a} {b} {c}", a="{b}", b="x") == "{b} x {c}"
