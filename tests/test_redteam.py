"""The red team: tries to break each change before final verification, and a
reproduced break blocks the merge."""
import json
import subprocess
import sys
from dataclasses import replace

import pytest

from runtime import redteam
from runtime.budget import Budget
from runtime.github_app import AppAuthError
from runtime.handover import Handover, Journal, task_digest
from runtime.live_pilot import STAGING, PilotRunner, advance_pilot, ensure_staging
from runtime.store import Store
from runtime.workspace import Workspace, WorkspaceError
from tests.fake_github import reply
from tests.test_autonomous import CI_GREEN, StagingAPI
from tests.test_caliber_agent import LOGIN, REPO, git, remote, team, writer  # noqa: F401
from tests.test_live_pilot import AUTHOR, PROJECT, SECRET, issue

A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40
ATTACK = {"tests/redteam/test_edge.py": "def test_edge():\n    assert False\n"}
TESTS = {"action": "run_tests"}
PASSED = {"action": "verdict", "verdict": "pass", "summary": "Checked"}
# The synthetic change is a value in docs/notes.md (agents may write Markdown).
READ = ('VALUES = dict(line.split(" = ") for line in '
        'open("docs/notes.md").read().splitlines())\n')
BREAKS = READ + '\n\ndef test_value_is_two():\n    assert VALUES["X"] == "2"\n'
HOLDS = READ + '\n\ndef test_value_is_digits():\n    assert VALUES["X"].isdigit()\n'

# Reads X while the module is collected: once X is renamed, it cannot collect.
COLLECTS_X = READ + '\nX = VALUES["X"]\n\n\ndef test_x():\n    assert X == "2"\n'


class Scripted:
    """Replays a fixed queue of actions per vendor, the red team included."""

    def __init__(self, vendor, openai_style, actions, seen):
        self.vendor, self.style, self.actions, self.seen = vendor, openai_style, actions, seen

    def __call__(self, method, url, headers, body, timeout):
        self.seen.append((self.vendor, body.decode()))
        return reply(self.vendor, self.style, self.actions.pop(0))


def build(value):
    return [{"action": "write", "path": "docs/notes.md", "content": f"X = {value}\n"},
            TESTS, {"action": "finish", "summary": "Done"}]


def attack(content, verdict):
    return [{"action": "write", "path": "tests/redteam/test_attack.py", "content": content},
            {"action": "verdict", "verdict": verdict, "summary": "X must be 2 per the task"}]


def setup(remote, scripts):  # noqa: F811
    api = StagingAPI(remote, checks=CI_GREEN)
    issue(api)["user"]["login"] = "maintainer"
    gh = writer(api)
    gh.merge_base = STAGING
    ensure_staging(gh, "ledger/core")
    store, seen = Store(), []
    providers = team(Budget(store, None, enabled=True, env={}))
    for provider in providers:
        provider.transport = Scripted(provider.vendor, provider.vendor != "anthropic",
                                      scripts[provider.vendor], seen)

    def advance():
        return advance_pilot(gh, lambda *, workforce: providers, store, LOGIN,
                             replace(PROJECT, base_branch=STAGING), 7,
                             task_digest(REPO, api.issues[7]), {AUTHOR}, SECRET, 8, 0,
                             allow_local=True, clone_url=str(remote), autonomous=True,
                             sleep=lambda _: None)
    return api, advance, seen


def journal(api):
    return Journal(writer(api), 7, task_digest(REPO, api.issues[7]), LOGIN, SECRET).read()


@pytest.fixture
def notes(monkeypatch):
    monkeypatch.setattr(PilotRunner, "_test_command",
                        lambda *_: f'{sys.executable} -B -c "open(\'docs/notes.md\').read()"')


def test_a_reproduced_break_blocks_the_merge_until_the_builder_fixes_it(remote, notes):  # noqa: F811
    # Issue 7: anthropic builds, google reviews, openai (who wrote nothing)
    # attacks and then verifies.
    scripts = {"anthropic": build(1) + build(2),
               "google": [TESTS, PASSED] * 2,
               "openai": attack(BREAKS, "broken") + attack(HOLDS, "held") + [TESTS, PASSED]}
    api, advance, seen = setup(remote, scripts)
    out = advance()
    assert out["stage_failed"] == "redteam" and not api.prs[100]["merged_at"], out
    assert "merged_to_staging" not in out
    broke = api.comments[100][-1]["body"]
    assert "broke" in broke and "merge is blocked" in broke and "test_attack.py" in broke
    rejected = [r for r in journal(api) if r.get("action") == "rejected"]
    assert rejected[0]["stage"] == "redteam" and rejected[0]["attack"] == {
        "tests/redteam/test_attack.py": BREAKS}
    assert rejected[0]["usd"] > 0  # the red team's spend is charged to the task
    # The attack never reached the branch: the red team does not push.
    assert "tests/redteam" not in git("ls-tree", "-r", "--name-only", "agent/issue-7",
                                      cwd=api.bare)

    out = advance()
    assert out["merged_to_staging"] is True and out["round"] == 2, out
    assert out["merge_checks"]["red_team_could_not_break_head"] is True
    assert all(not queue for queue in scripts.values())  # every scripted step was used
    revision = [body for vendor, body in seen if vendor == "anthropic" and "REVISION" in body]
    assert revision and "RED-TEAM TESTS" in revision[0] and "test_value_is_two" in revision[0]
    replays = [e for e in out["agent_events"] if e.get("status") == "replay"]
    assert replays == [{"stage": "redteam", "status": "replay", "redteam": "held"}]
    assert git("show", "agent/issue-7:docs/notes.md", cwd=api.bare) == "X = 2"


def test_an_earlier_break_is_replayed_first_and_blocks_without_a_model_call(remote, notes):  # noqa: F811
    scripts = {"anthropic": build(1) + build(3),
               "google": [TESTS, PASSED] * 2,
               "openai": attack(BREAKS, "broken")}
    api, advance, seen = setup(remote, scripts)
    assert advance()["stage_failed"] == "redteam"
    calls = sum(vendor == "openai" for vendor, _ in seen)
    out = advance()  # the builder's revision (X = 3) still fails the earlier test
    assert out["stage_failed"] == "redteam", out
    assert sum(vendor == "openai" for vendor, _ in seen) == calls  # no paid red-team call
    assert "again with an earlier test" in api.comments[100][-1]["body"]
    rejected = [r for r in journal(api) if r.get("action") == "rejected"]
    assert [r["stage"] for r in rejected] == ["redteam", "redteam"] and rejected[1]["usd"] == 0
    assert all(not queue for queue in scripts.values())


def test_a_claimed_break_that_does_not_reproduce_is_not_a_break(remote, notes):  # noqa: F811
    scripts = {"anthropic": build(2), "google": [TESTS, PASSED],
               "openai": attack(HOLDS, "broken") + [TESTS, PASSED]}
    api, advance, _ = setup(remote, scripts)
    out = advance()
    assert out["merged_to_staging"] is True, out
    passed = [r for r in journal(api) if r.get("stage") == "redteam" and r["action"] == "passed"]
    assert passed[0]["redteam"] == "held"
    assert any("could not break" in r["body"] for r in api.reviews[100])


def test_an_inconclusive_red_team_run_blocks_the_merge_for_a_human(remote, notes):  # noqa: F811
    scripts = {"anthropic": build(2), "google": [TESTS, PASSED],
               "openai": attack("def test_broken_syntax(:\n", "broken")}
    api, advance, _ = setup(remote, scripts)
    out = advance()
    assert out["stage_failed"] == "redteam" and "merged_to_staging" not in out, out
    assert "neither a pass nor a break" in api.comments[100][-1]["body"]
    records = journal(api)
    assert records[-1]["action"] == "inconclusive" and records[-1]["redteam"] == "invalid"
    assert not any(r.get("stage") == "redteam" and r["action"] == "passed" for r in records)
    with pytest.raises(AppAuthError, match="inconclusive; a human must review"):
        advance()  # nothing proceeds until a human has looked
    assert not api.prs[100]["merged_at"]


def test_an_earlier_break_that_cannot_be_rechecked_stays_unresolved(remote, notes):  # noqa: F811
    # The revision renames the value, so the earlier test no longer collects:
    # the break is not shown fixed, so nothing proceeds and a human decides.
    rename = [{"action": "write", "path": "docs/notes.md", "content": "Y = 2\n"}, TESTS,
              {"action": "finish", "summary": "Renamed"}]
    scripts = {"anthropic": build(1) + rename, "google": [TESTS, PASSED] * 2,
               "openai": attack(COLLECTS_X, "broken")}
    api, advance, seen = setup(remote, scripts)
    assert advance()["stage_failed"] == "redteam"
    calls = sum(vendor == "openai" for vendor, _ in seen)
    out = advance()
    assert out["stage_failed"] == "redteam", out
    assert sum(vendor == "openai" for vendor, _ in seen) == calls  # no fresh attack
    assert "An earlier red-team break" in api.comments[100][-1]["body"]
    assert journal(api)[-1]["action"] == "inconclusive"
    with pytest.raises(AppAuthError, match="inconclusive"):
        advance()
    assert all(not queue for queue in scripts.values())


# -- the runtime's reproduction ------------------------------------------------

@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run("git init -q && echo x > a.txt && git add a.txt && git -c user.name=t "
                   "-c user.email=t@t commit -qm init", shell=True, cwd=root, check=True)
    return Workspace(root)


def test_only_new_test_files_under_tests_redteam_can_be_written_or_run(ws):
    for path in ("tests/test_x.py", "tests/redteam/x.py", "tests/redteam/../../a.txt",
                 "runtime/live_pilot.py", ".github/workflows/x.yml", "tests/redteam/test_x.txt"):
        with pytest.raises(WorkspaceError):
            redteam.write(ws, path, "def test_x(): pass\n")
    with pytest.raises(WorkspaceError, match="no attack"):
        redteam.collect(ws)
    redteam.write(ws, "tests/redteam/test_x.py", "def test_x():\n    assert True\n")
    assert redteam.collect(ws) == {"tests/redteam/test_x.py": "def test_x():\n    assert True\n"}
    (ws.root / "a.txt").write_text("changed")  # anything else in the checkout: refused
    with pytest.raises(WorkspaceError, match="only add new test files"):
        redteam.collect(ws)


def test_the_runtime_counts_a_break_only_when_it_fails_twice(ws, tmp_path):
    def verdict(text):
        path = f"tests/redteam/test_{abs(hash(text)) % 10**6}.py"
        redteam.write(ws, path, text)
        return redteam.reproduce(ws, [path])[0]
    assert verdict("def test_ok():\n    assert 1 == 1\n") == "held"
    assert verdict("def test_bad():\n    assert 1 == 2\n") == "broken"
    assert verdict("def test_syntax(:\n") == "invalid"  # not collected: no break
    assert verdict("x = 1\n") == "invalid"  # no tests at all
    flag = tmp_path / "flag"
    flaky = (f"from pathlib import Path\n\n\ndef test_flaky():\n    p = Path({str(flag)!r})\n"
             "    first = not p.exists()\n    p.write_text('x')\n    assert not first\n")
    assert verdict(flaky) == "flaky"


BREAK = "def test_edge():\n    assert False\n"
SKIP_HOOK = ("import pytest\n\n\ndef pytest_collection_modifyitems(items):\n"
             "    for item in items:\n        item.add_marker(pytest.mark.{}('x'))\n")


@pytest.mark.parametrize("path,text", [
    # A builder's conftest that skips, xfails or deselects the attack.
    ("tests/conftest.py", SKIP_HOOK.format("skip")),
    ("tests/conftest.py", SKIP_HOOK.format("xfail")),
    ("conftest.py", "def pytest_collection_modifyitems(items):\n    items.clear()\n"),
    ("tests/redteam/conftest.py", SKIP_HOOK.format("skip")),
    # Ini options from the head.
    ("pytest.ini", "[pytest]\naddopts = -p no:python\n"),
    ("pyproject.toml", "[tool.pytest.ini_options]\naddopts = '--co'\n"),
    ("setup.cfg", "[tool:pytest]\naddopts = -k nothing\n"),
    # A module shadowing pytest itself, or a plugin by name.
    ("pytest.py", "import sys\nsys.exit(0)\n"),
    ("tests/redteam/pytest.py", "import sys\nsys.exit(0)\n"),
])
def test_nothing_the_builder_commits_can_neutralise_a_break(ws, path, text):
    (ws.root / path).parent.mkdir(parents=True, exist_ok=True)
    (ws.root / path).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=ws.root, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "b"],
                   cwd=ws.root, check=True)
    redteam.write(ws, "tests/redteam/test_edge.py", BREAK)
    assert redteam.reproduce(ws, ["tests/redteam/test_edge.py"])[0] == "broken"


def test_a_skip_or_xfail_is_never_a_clean_pass(ws):
    (ws.root / "lib.py").write_text("import pytest\npytest.skip('nope', allow_module_level=True)\n")
    for name, text in [("skipped", "import lib\n\n\ndef test_x():\n    assert True\n"),
                       ("xfailed", "import pytest\n\n\n@pytest.mark.xfail\n"
                                   "def test_x():\n    assert False\n"),
                       ("xpassed", "import pytest\n\n\n@pytest.mark.xfail\n"
                                   "def test_x():\n    assert True\n")]:
        path = f"tests/redteam/test_{name}.py"
        redteam.write(ws, path, text)
        assert redteam.reproduce(ws, [path])[0] == "invalid", name  # inconclusive
    redteam.write(ws, "tests/redteam/test_mixed.py",
                  "import pytest\n\n\ndef test_a():\n    assert False\n\n\n"
                  "@pytest.mark.skip\ndef test_b():\n    pass\n")
    assert redteam.reproduce(ws, ["tests/redteam/test_mixed.py"])[0] == "broken"


def test_the_attack_still_imports_the_code_under_test(ws):
    (ws.root / "pkg").mkdir()
    (ws.root / "pkg" / "__init__.py").write_text("VALUE = 2\n")
    redteam.write(ws, "tests/redteam/test_pkg.py",
                  "from pkg import VALUE\n\n\ndef test_value():\n    assert VALUE == 2\n")
    assert redteam.reproduce(ws, ["tests/redteam/test_pkg.py"])[0] == "held"


# -- the signed journal --------------------------------------------------------

def _start(stage, vendor, head, attempt=1):
    return {"action": "start", "stage": stage, "head": head, "attempt": attempt,
            "vendor": vendor, "peer": f"peer-{vendor}"}


def _pass(stage, vendor, head, result, **extra):
    return {**_start(stage, vendor, head), "action": "passed", "result": result,
            "tests_passed": True, "usd": 0.5, **extra}


def _through_review():
    return [_start("ready", "a", None), _pass("ready", "a", None, A),
            _start("review:1", "b", A), _pass("review:1", "b", A, B)]


def test_the_red_team_comes_after_review_and_before_verification():
    h = Handover(_through_review())
    assert h.stage == "redteam" and h.excluded("redteam") == {"a", "b"}
    with pytest.raises(AppAuthError, match="independence"):
        Handover(_through_review() + [_start("redteam", "a", B)])  # the builder may not attack
    with pytest.raises(AppAuthError, match="involved vendor"):
        h.next_intent("b", "peer-b")  # nor the reviewer who edited it
    records = _through_review() + [_start("redteam", "c", B),
                                   _pass("redteam", "c", B, B, redteam="held")]
    h = Handover(records)
    # It wrote nothing, so the same vendor still verifies the exact head it attacked.
    assert h.stage == "review:2" and h.redteam_head == B and h.next_intent("c", "peer-c")
    h = Handover(records + [_start("review:2", "c", B), _pass("review:2", "c", B, B)])
    assert h.stage == "awaiting:ci" and h.charged_usd == 2.0  # red team charged to the task


def test_the_red_team_cannot_change_the_head_or_break_without_its_tests():
    with pytest.raises(AppAuthError):
        Handover(_through_review() + [_start("redteam", "c", B),
                                      _pass("redteam", "c", B, C, redteam="held")])
    with pytest.raises(AppAuthError, match="test evidence"):
        Handover(_through_review() + [_start("redteam", "c", B),
                                      _pass("redteam", "c", B, B, redteam="broken")])
    for verdict in ("flaky", "invalid"):  # inconclusive evidence is never a pass
        with pytest.raises(AppAuthError, match="test evidence"):
            Handover(_through_review() + [_start("redteam", "c", B),
                                          _pass("redteam", "c", B, B, redteam=verdict)])
    unsure = {**_start("redteam", "c", B), "action": "inconclusive", "redteam": "flaky",
              "attack": ATTACK, "tests_passed": False, "usd": 0.3}
    h = Handover(_through_review() + [_start("redteam", "c", B), unsure])
    assert h.rejected and h.inconclusive and not h.can_recruit() and h.redteam_head is None
    with pytest.raises(AppAuthError, match="a human must review"):
        h.next_intent("c", "peer-c")
    with pytest.raises(AppAuthError, match="inconclusive"):
        Handover(_through_review() + [_start("redteam", "c", B), {**unsure, "redteam": "held"}])
    broke = {**_start("redteam", "c", B), "action": "rejected", "findings": "x", "usd": 0.4}
    with pytest.raises(AppAuthError, match="lacks its tests"):
        Handover(_through_review() + [_start("redteam", "c", B), broke])
    with pytest.raises(AppAuthError, match="lacks its tests"):
        Handover(_through_review() + [_start("redteam", "c", B),
                                      {**broke, "attack": {"runtime/x.py": "boom"}}])
    h = Handover(_through_review() + [_start("redteam", "c", B), {**broke, "attack": ATTACK}])
    # A break is a rejection: the change goes back to its builder with the tests.
    assert h.stage == "ready" and h.round == 1 and h.attacks == [ATTACK] and h.head == B


def test_a_journal_signed_before_the_red_team_still_gets_one_before_ci():
    legacy = _through_review() + [_start("review:2", "c", B), _pass("review:2", "c", B, B)]
    h = Handover(legacy)
    assert h.stage == "redteam" and h.excluded("redteam") == {"a", "b"}
    assert [t[2] for t in h.store_touches()] == ["ready", "review:1"]
    h = Handover(legacy + [_start("redteam", "c", B), _pass("redteam", "c", B, B, redteam="held")])
    assert h.stage == "awaiting:ci"  # verified at this head already; not verified twice


def test_valid_attacks_are_small_and_scoped():
    assert redteam.valid_attack(ATTACK)
    assert not redteam.valid_attack({})
    assert not redteam.valid_attack({"tests/redteam/test_x.py": "x" * 9000})
    assert not redteam.valid_attack({f"tests/redteam/test_{i}.py": "" for i in range(6)})
    assert not redteam.valid_attack({"tests/test_x.py": ""})
    assert json.loads(json.dumps(ATTACK)) == ATTACK
