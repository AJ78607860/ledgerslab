"""The versioned agent definition (agents/): same behaviour, strict loading."""
import dataclasses
import hashlib
import json

import pytest

from runtime import agent as agent_mod
from runtime import peers, router
from runtime.agent import Agent
from runtime.bench import copy_tree
from runtime.agent_definition import (AGENTS_DIR, DefinitionError, at_commit, current, fill, git,
                                      load)

# SHA-256 of every prompt as the code built it before agents/ existed (staging
# at 84b8c03). A version, once tagged, never changes: a new prompt is a new tag.
GOLDEN = {"agents-v1": {
    "build/code/20":
        "8a50c4d7a4007976d221770ded51725b3ee88ca94c0ef1066f684afe050c7113",
    "build/code/40":
        "430757391106938e31d29132c50bcc41d5e3d5e4917b7a36c3599fad33094b94",
    "build/docs/20":
        "28f6103603b94f42b084761f3b9cd35ec48cfa037a40571924bcaf799cc93e18",
    "build/docs/40":
        "7c843b639a5a5dd5180735cc677aa2762079af4dffdd975135915ed654dcc156",
    "improve/code/20":
        "e9282295077e712076eb3d19cdaedce44df86df7cb51d0fde9bcafe59c88578b",
    "improve/code/40":
        "77eb8c42d9d5cb224eab4c55b6fd42cb4d18d216f62ab902675dc7a448d66fb0",
    "improve/docs/20":
        "348b85b360eee67e5d4c5c605620a418ba0b10cd2bb8109908984844d13e3ba9",
    "improve/docs/40":
        "da46771debf324af58bcd84935dbe309b9b4f0183a4a8ca1f5569d1e77952b29",
    "verify/code/20":
        "4e212cbe30878f031ece99a722593e5a82c149f9c4b867fd86a74141f5233654",
    "verify/code/40":
        "1efb529b698721cb7d44a88aad220928fe5a20308653f39a2d8b3e710f068358",
    "verify/docs/20":
        "4e212cbe30878f031ece99a722593e5a82c149f9c4b867fd86a74141f5233654",
    "verify/docs/40":
        "1efb529b698721cb7d44a88aad220928fe5a20308653f39a2d8b3e710f068358",
    "redteam/code/20":
        "e608ca3662c9ec243b464fd61072eea53962824b6685276cfd411ba5a2a75c03",
    "redteam/code/40":
        "3d849a1865a6205c251ed799d994df0eaf4ecd729dda4144af8319042f2a51f8",
    "redteam/docs/20":
        "e608ca3662c9ec243b464fd61072eea53962824b6685276cfd411ba5a2a75c03",
    "redteam/docs/40":
        "3d849a1865a6205c251ed799d994df0eaf4ecd729dda4144af8319042f2a51f8",
    "peer_review":
        "1177bc8637c42dcef1089a0caf99b0427d5e70c317d9ef928ca84e0c42fe4785"
}}
SETTINGS = {"agents-v1": {
    "harness": {"max_steps": 30, "max_steps_pilot": 20, "max_steps_autonomous": 40,
                "max_tokens": 16_000, "max_result": 6_000, "keep_full_results": 2,
                "context_budget": 48_000, "elided": 300, "max_notes": 12, "max_note": 400,
                "max_free_retries": 6, "max_blocked_finishes": 2},
    "routing": {"window": 30, "min_attempts": 6, "bench_min": 3, "bench_share": 0.5,
                "explore_every": 5, "prior_weight": 1.0}}}


class Code:
    pilot_docs_only = False


class Docs:
    pilot_docs_only = True


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_moving_prompts_into_files_changed_no_prompt():
    for name, expected in GOLDEN[current().version].items():
        if name == "peer_review":
            assert sha(peers.REVIEW_SYSTEM) == expected
            continue
        mode, scope, steps = name.split("/")
        agent = Agent(None, Docs() if scope == "docs" else Code(), "t", max_steps=int(steps))
        assert sha(agent.system(mode)) == expected, name


def expected():
    """The running version's settings, as recorded here when it was tagged."""
    return SETTINGS[current().version]


def test_the_running_version_has_its_recorded_settings():
    harness, routing = expected()["harness"], expected()["routing"]
    assert current().harness == harness and current().routing == routing
    agent = Agent(None, Code(), "t")
    assert agent.max_steps == harness["max_steps"] and agent.max_tokens == harness["max_tokens"]
    assert agent_mod.MAX_FREE_RETRIES == harness["max_free_retries"]
    assert router.EXPLORE_EVERY == routing["explore_every"] and router.WINDOW == routing["window"]


@pytest.mark.parametrize("command,setting", [
    (["agent"], "max_steps"), (["dispatch", "--issue", "1", "--approved-digest", "x"], "max_steps_pilot"),
    (["run", "--discover"], "max_steps_autonomous"), (["worker", "--once"], "max_steps_autonomous"),
    (["missions", "--discover"], "max_steps_autonomous"), (["bench", "run", "--list"], "max_steps"),
    (["run", "--discover", "--max-steps", "7"], None)])
def test_each_command_keeps_its_step_limit(command, setting, monkeypatch):
    from runtime import __main__ as cli
    seen = []
    monkeypatch.setattr(cli, f"cmd_{command[0]}", lambda args: seen.append(args.max_steps) or 0)
    assert cli.main(["--state", ":memory:", *command]) == 0
    assert seen == [expected()["harness"][setting] if setting else 7]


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
    (folder / "extra.json").write_text("{}")
    with pytest.raises(DefinitionError, match="extra.json"):
        load(folder)
    (folder / "extra.json").unlink()
    (folder / "prompts" / "protocol.md").write_text("Reply with JSON.\n")
    with pytest.raises(DefinitionError, match="protocol"):
        load(folder)
    (folder / "prompts" / "protocol.md").unlink()
    with pytest.raises(DefinitionError, match="protocol.md"):
        load(folder)


def test_a_linked_file_is_refused_from_disk_and_from_git(folder, tmp_path):
    (folder / "prompts" / "rules.md").rename(tmp_path / "elsewhere.md")
    (folder / "prompts" / "rules.md").symlink_to(tmp_path / "elsewhere.md")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c",
                                                 "user.email=t@example.invalid", "commit", "-qm", "x"]):
        git(tmp_path, *args)
    for read in (lambda: load(folder), lambda: at_commit(tmp_path, "HEAD")):
        with pytest.raises(DefinitionError, match="plain files"):
            read()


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
