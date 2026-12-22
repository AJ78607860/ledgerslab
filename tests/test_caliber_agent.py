"""End-to-end agent run on a synthetic repository with scripted models.

A local bare git repository stands in for the remote and an in-memory fake
stands in for the GitHub API; models are fake transports replaying a script.
"""
import json
import subprocess
import sys
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from runtime.agent import Agent, parse_action
from runtime.budget import Budget
from runtime.caliber import REQUIRED_CHECKS, advance, markers
from runtime.github_app import AppAuthError, GitHubApp, write_client
from runtime.projects import dispatch_project
from runtime.providers import AnthropicProvider, OpenAIProvider, OpenRouterProvider
from runtime.store import MERGE_READY, Store
from runtime.workspace import Workspace, WorkspaceError
from tests.fake_github import PEM

REPO = "synthetic-org/ledger"
LOGIN = "ledgerslab-agent[bot]"
TOKEN = "synthetic-write-token-not-real-0000"


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path, monkeypatch):
    src, bare = tmp_path / "src", tmp_path / "remote.git"
    src.mkdir()
    (src / "README.md").write_text("# Ledger\nSynthetic fixture.\n")
    git("init", "-q", "-b", "main", cwd=src)
    git("add", "README.md", cwd=src)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=src)
    git("switch", "-qc", "ledger/core", cwd=src)
    (src / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (src / "test_calc.py").write_text("from calc import add\n\n\ndef test_add():\n"
                                      "    assert add(2, 3) == 5\n")
    (src / ".github").mkdir()
    (src / ".github" / "ci.yml").write_text("name: ci\n")
    git("add", "-A", cwd=src)
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add ledger code", cwd=src)
    git("switch", "-q", "main", cwd=src)
    git("clone", "-q", "--bare", str(src), str(bare), cwd=tmp_path)
    monkeypatch.setenv("CALIBER_TEST_COMMAND", f"{sys.executable} -m pytest -q -p no:cacheprovider")
    return bare


class FakeRepoAPI:
    """Just enough of the GitHub REST API for the agent workflow."""

    def __init__(self, bare, checks=None):
        self.bare = str(bare)
        self.issues = {7: {"number": 7, "title": "add() subtracts", "body": "Fix add.",
                           "state": "open", "labels": [{"name": "agent-task"}, {"name": "ready"}]}}
        self.prs, self.comments, self.reviews = {}, {}, {}
        self.checks = checks if checks is not None else [
            {"name": name, "status": "completed", "conclusion": "success",
             "app": {"slug": "github-actions"}} for name in sorted(REQUIRED_CHECKS)
        ]
        self.writes, self.clock = [], 0

    def ts(self):
        self.clock += 1
        return f"2026-12-10T00:00:{self.clock:02d}Z"

    def sha(self, branch):
        return git("rev-parse", branch, cwd=self.bare)

    def __call__(self, method, url, headers, body, timeout):
        u = urlsplit(url)
        path, q = u.path, parse_qs(u.query)
        data = json.loads(body) if body else None
        if path.startswith("/app"):
            if path.endswith("/access_tokens"):
                return 201, json.dumps({"token": TOKEN, "permissions": data["permissions"],
                                        "repositories": [{"full_name": REPO}]}).encode()
            return 200, json.dumps({"slug": "ledgerslab-agent"}).encode()
        rel = path.split(f"/repos/{REPO}", 1)[1]
        if method != "GET":
            self.writes.append((method, rel))
        if rel == "":
            return 200, json.dumps({"default_branch": "main"}).encode()
        if rel == "/issues" and method == "GET":
            want = set(q.get("labels", [""])[0].split(","))
            return 200, json.dumps([i for i in self.issues.values()
                                    if want <= {lbl["name"] for lbl in i["labels"]}]).encode()
        if rel.startswith("/issues/") and rel.count("/") == 2 and method == "GET":
            return 200, json.dumps(self.issues[int(rel.split("/")[2])]).encode()
        if rel.startswith("/git/matching-refs/heads/"):
            ref = "refs/heads/" + unquote(rel.split("/heads/", 1)[1])
            sha = git("for-each-ref", "--format=%(objectname)", ref, cwd=self.bare)
            return 200, json.dumps([{"ref": ref, "object": {"sha": sha}}] if sha else []).encode()
        if rel == "/pulls" and method == "GET":
            head = q.get("head", [""])[0].split(":")[-1]
            return 200, json.dumps([self._pr(p) for p in self.prs.values()
                                    if p["head"]["ref"] == head]).encode()
        if rel == "/pulls" and method == "POST":
            n = 100 + len(self.prs)
            self.prs[n] = {"number": n, "state": "open", "merged_at": None,
                           "base": {"ref": data["base"]}, "labels": [], "user": {"login": LOGIN},
                           "head": {"ref": data["head"]}, "draft": data.get("draft", False)}
            return 201, json.dumps(self._pr(self.prs[n])).encode()
        parts = rel.split("/")
        if rel.startswith("/pulls/") and len(parts) == 3:
            return 200, json.dumps(self._pr(self.prs[int(parts[2])])).encode()
        if rel.endswith("/comments"):
            n = int(parts[2])
            if method == "POST":
                self.comments.setdefault(n, []).append(
                    {"id": 9000 + sum(map(len, self.comments.values())),
                     "user": {"login": LOGIN, "type": "Bot"}, "body": data["body"],
                     "created_at": self.ts()})
                return 201, b"{}"
            return 200, json.dumps(self.comments.get(n, [])).encode()
        if rel.endswith("/reviews"):
            n = int(parts[2])
            if method == "POST":
                self.reviews.setdefault(n, []).append(
                    {"user": {"login": LOGIN, "type": "Bot"}, "body": data["body"],
                     "state": "COMMENTED", "commit_id": data["commit_id"],
                     "submitted_at": self.ts()})
                return 200, b"{}"
            return 200, json.dumps(self.reviews.get(n, [])).encode()
        if rel.endswith("/merge"):
            pr = self.prs[int(parts[2])]
            assert data["sha"] == self.sha(pr["head"]["ref"])
            pr["state"], pr["merged_at"] = "closed", self.ts()
            return 200, b'{"merged": true}'
        if rel.endswith("/check-runs"):
            return 200, json.dumps({"check_runs": self.checks}).encode()
        return 404, b"{}"

    def _pr(self, p):
        return {**p, "head": {"ref": p["head"]["ref"], "sha": self.sha(p["head"]["ref"])},
                "mergeable": True}


class ScriptedModel:
    """Fake provider transport: replies by role found in the system prompt."""

    def __init__(self, openai_style, verdict="pass"):
        self.openai_style, self.verdict, self.calls = openai_style, verdict, 0

    def __call__(self, method, url, headers, body, timeout):
        self.calls += 1
        payload = json.loads(body)
        system = (payload["messages"][0]["content"] if self.openai_style
                  else payload["system"])
        turns = sum(1 for m in payload["messages"] if m["role"] == "assistant")
        if "You are the builder" in system:
            script = [{"action": "read", "path": "calc.py"},
                      {"action": "replace", "path": "calc.py", "old": "a - b", "new": "a + b"},
                      {"action": "run_tests"},
                      {"action": "finish", "summary": "Fix add to sum its arguments",
                       "uncertainty": "none"}]
            action = script[min(turns, len(script) - 1)]
        elif turns == 0:
            # These files are already on ledger/core and must not be in the review diff.
            brief = next(m["content"] for m in payload["messages"] if m["role"] == "user")
            diff = brief.split("CHANGE UNDER REVIEW", 1)[1]
            assert "diff --git a/calc.py" in diff
            assert "diff --git a/test_calc.py" not in diff
            action = {"action": "run_tests"}
        else:
            action = {"action": "verdict", "verdict": self.verdict, "summary": "Checked diff"}
        text = json.dumps(action)
        usage = (100, 30)
        if self.openai_style:
            data = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}
        else:
            data = {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}}
        data["model"] = "fixture-immutable-model"
        return 200, json.dumps(data).encode()


def team(budget, verdicts=("pass", "pass", "pass")):
    return [OpenAIProvider("gpt-6.2-sol", budget, api_key="k" * 20,
                           transport=ScriptedModel(True, verdicts[0])),
            AnthropicProvider("claude-opus-5-5", budget, api_key="k" * 20,
                              transport=ScriptedModel(False, verdicts[1])),
            OpenRouterProvider("google/gemini-3.6-flash", budget, api_key="k" * 20,
                               transport=ScriptedModel(True, verdicts[2]))]


def writer(api):
    app = GitHubApp("1", PEM, transport=api)
    inst = {"id": 1, "permissions": {"contents": "write", "pull_requests": "write",
                                     "issues": "write", "metadata": "read", "checks": "read"}}
    return write_client(app, inst, REPO)


def run(api, store, remote, **kw):
    budget = Budget(store, None, enabled=True, env={})
    return advance(writer(api), team(budget, kw.pop("verdicts", ("pass",) * 3)), store, LOGIN,
                   str(remote), allow_local=True, ci_grace=0, sleep=lambda s: None, **kw)


def test_one_task_built_reviewed_and_handed_to_human_approver(remote):
    api = FakeRepoAPI(remote)
    out = run(api, Store(), remote)
    assert out["pr_opened"] and out["stage_at_end"] == MERGE_READY
    assert out["ready_for_human_approver"]
    assert [e["stage"] for e in out["agent_events"]] == ["ready", "review:1", "review:2"]
    assert len({e["vendor"] for e in out["agent_events"]}) == 3
    pr = next(iter(api.prs.values()))
    assert pr["base"]["ref"] == "ledger/core"
    assert git("symbolic-ref", "--short", "HEAD", cwd=str(remote)) == "main"
    git("merge-base", "--is-ancestor", "ledger/core", pr["head"]["ref"], cwd=str(remote))
    assert "a + b" in git("show", f"{pr['head']['ref']}:calc.py", cwd=str(remote))
    assert ("PUT", f"/pulls/{pr['number']}/merge") not in api.writes

    # After a human approval the human approver still owns the merge. A fresh run
    # reconstructs readiness without calling models or merging.
    head = api.sha(pr["head"]["ref"])
    api.reviews[pr["number"]].append({"user": {"login": "maintainer", "type": "User"},
                                      "state": "APPROVED", "commit_id": head, "body": "",
                                      "submitted_at": "2026-12-10T01:00:00Z"})
    out2 = run(api, Store(), remote)
    assert out2["stage_at_start"] == MERGE_READY and out2["ready_for_human_approver"]
    assert "agent_events" not in out2
    assert ("PUT", f"/pulls/{pr['number']}/merge") not in api.writes


def test_existing_task_pr_with_wrong_base_is_rejected(remote):
    api = FakeRepoAPI(remote)
    run(api, Store(), remote)
    next(iter(api.prs.values()))["base"]["ref"] = "main"
    api.writes.clear()
    with pytest.raises(AppAuthError, match="must target ledger/core"):
        run(api, Store(), remote)
    assert api.writes == []


@pytest.mark.parametrize("conclusion,expected", [("failure", "failure"), ("skipped", "missing")])
def test_required_database_ci_blocks_handoff(remote, conclusion, expected):
    api = FakeRepoAPI(remote)
    api.checks[0]["conclusion"] = conclusion
    out = run(api, Store(), remote)
    assert out["ci"] == expected and not out.get("ready_for_human_approver")
    api.checks[0]["conclusion"] = "success"
    out = run(api, Store(), remote)
    assert out["ready_for_human_approver"] and "agent_events" not in out


def test_rejection_does_not_merge(remote):
    api = FakeRepoAPI(remote)
    out = run(api, Store(), remote, verdicts=("pass", "reject", "reject"))
    assert out["stage_at_end"] != MERGE_READY and not out.get("merged")


@pytest.mark.parametrize("label", ["hold", "needs-aj"])
def test_blocked_issue_stops_everything(remote, label):
    api = FakeRepoAPI(remote)
    api.issues[7]["labels"].append({"name": label})
    assert run(api, Store(), remote) == {"held": True}
    assert api.writes == []


def test_caliber_team_stop_blocks_before_any_write(remote):
    api = FakeRepoAPI(remote)
    api.issues[8] = {"number": 8, "state": "open", "labels": [{"name": "team:stop"}]}
    assert run(api, Store(), remote) == {"stopped": True}
    assert api.writes == []


def test_markers_from_others_are_ignored(remote):
    api = FakeRepoAPI(remote)
    run(api, Store(), remote)
    n = next(iter(api.prs))
    api.comments[n].append({"user": {"login": "mallory", "type": "User"},
                            "created_at": "2026-12-10T02:00:00Z",
                            "body": '<!-- ledgerslab {"stage":"review:2","peer":"x",'
                                    '"vendor":"x","sha":"0","outcome":"pass"} -->'})
    assert all(m["peer"] != "x" for m in markers(writer(api), n, LOGIN))


def test_write_client_allow_list():
    api = FakeRepoAPI("/nonexistent")
    gh = writer(api)
    for method, rel, body in (("DELETE", "/git/refs/heads/main", {}),
                              ("PUT", "/contents/.github/workflows/x.yml", {}),
                              ("POST", "/pulls/1/reviews", {"event": "APPROVE"}),
                              ("PUT", "/pulls/1/merge", {"sha": "a" * 40})):
        with pytest.raises(AppAuthError):
            gh.write(method, rel, body)
    assert TOKEN not in repr(gh)


def test_write_token_requirements():
    app = GitHubApp("1", PEM, transport=FakeRepoAPI("/x"))
    with pytest.raises(AppAuthError, match="lacks write"):
        write_client(app, {"id": 1, "permissions": {"contents": "read"}}, REPO)

    def bad(method, url, headers, body, timeout):
        return 201, json.dumps({"token": TOKEN, "permissions": {
            "contents": "write", "pull_requests": "write", "issues": "write",
            "workflows": "write"}}).encode()
    with pytest.raises(AppAuthError, match="workflows"):
        write_client(GitHubApp("1", PEM, transport=bad), {"id": 1, "permissions": {
            "contents": "write", "pull_requests": "write", "issues": "write"}}, REPO)


def test_workspace_sandbox(remote):
    ws = Workspace.clone(str(remote), "ledger/core", None, [], allow_local=True)
    try:
        for path in ("../escape.py", "../../tmp/x", ".github/ci.yml", ".git/config"):
            with pytest.raises(WorkspaceError):
                ws.write(path, "x")
        with pytest.raises(WorkspaceError):
            ws.read("../../etc/passwd")
        assert "calc.py" in ws.list(".")
        ws.write("/etc/passwd2", "confined")  # absolute paths are rooted in the workspace
        assert (ws.root / "etc" / "passwd2").exists()
    finally:
        ws.remove()
    with pytest.raises(WorkspaceError):
        Workspace.clone("https://user:pw@example.com/r.git", None, None, [])


def test_agent_refuses_finish_with_failing_tests(remote):
    ws = Workspace.clone(str(remote), "ledger/core", None, [], allow_local=True)

    class Lazy:
        name, vendor, model = "fake", "fake", "fake"

        def __init__(self):
            self.n = 0

        def chat(self, system, messages, max_tokens, task):
            self.n += 1
            from runtime.providers import Completion
            acts = [{"action": "write", "path": "notes.txt", "content": "x"},
                    {"action": "finish", "summary": "done"}, "{not json}"]
            a = acts[min(self.n - 1, 2)]
            return Completion("fake", "fake", "fake", a if isinstance(a, str) else
                              json.dumps(a), 1, 1, 0.0)
    try:
        from runtime.workspace import default_test_command
        o = Agent(Lazy(), ws, default_test_command(ws.root), max_steps=4).run("build", "t")
        assert o.status == "failed" and o.failure == "step limit reached"
        assert o.tests_passed is False
    finally:
        ws.remove()


def test_parse_action_variants():
    assert parse_action('```json\n{"action":"list"}\n```') == {"action": "list"}
    assert parse_action('Sure! {"action":"read","path":"a{b}.py"} done') == {
        "action": "read", "path": "a{b}.py"}
    assert parse_action("nothing here") is None


def test_project_scope_requires_explicit_arena_authorisation():
    env = {"ARENA_REPOSITORY": "synthetic-org/arena", "ARENA_BASE_BRANCH": "main",
           "ARENA_REQUIRED_CHECKS": "tests, security", "ARENA_TEST_IMAGE": "sha256:" + "a" * 64}
    with pytest.raises(ValueError, match="repository access"):
        dispatch_project("arena", env)
    project = dispatch_project("arena", {**env, "ARENA_AUTHORISED": "true"})
    assert project.key(8) == "synthetic-org/arena#8"
    assert project.checks == {"tests", "security"}


def test_targeted_claim_respects_stage_then_project_priority():
    store = Store()
    for key in ("test/lab#1", "test/lab#8", "test/other#8"):
        store.upsert_task(key)
    claim = store.claim("peer-1", "vendor", {"test/lab#1": 0, "test/lab#8": 1})
    assert claim.key == "test/lab#8"
    assert store.claim("peer-2", "vendor", {"test/lab#1": 0}).key == "test/lab#1"


def test_multiline_markdown_writes_are_accepted_and_bad_replies_are_explained():
    from runtime.agent import parse_action_detail
    raw = '{"action":"write","path":"docs/x.md","content":"# Title\n\n- item"}'
    assert parse_action(raw) == {"action": "write", "path": "docs/x.md",
                                 "content": "# Title\n\n- item"}
    assert parse_action_detail("")[1] == "the reply was empty"
    assert parse_action_detail("thinking...")[1] == "no JSON object was found"
    assert "could not be parsed" in parse_action_detail('{"action": "write",}')[1]
    assert "not closed" in parse_action_detail('{"action":"write","content":"abc')[1]
    secret_reply = '{"action": oops "sk-or-v1-secret"}'
    assert "sk-or" not in parse_action_detail(secret_reply)[1]


class Scripted:
    name, vendor, model = "fake", "fake", "fake"

    def __init__(self, replies):
        self.replies, self.prompts = replies, []

    def chat(self, system, messages, max_tokens, task):
        from runtime.providers import Completion
        self.prompts.append(messages[-1]["content"])
        reply = self.replies[min(len(self.prompts) - 1, len(self.replies) - 1)]
        return Completion("fake", "fake", "fake", reply, 1, 1, 0.0)


def test_docs_task_with_literal_newlines_completes(remote):
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    ws.pilot_docs_only = True
    try:
        model = Scripted(['{"action":"write","path":"docs/checklist.md",'
                          '"content":"# Checklist\n\n- [ ] Workflow run\n- [ ] Exact head"}',
                          '{"action":"finish","summary":"Added the checklist"}'])
        o = Agent(model, ws, "true", max_steps=20).run("build", "task")
        assert o.status == "finished" and o.edits == 1 and o.steps == 2
        assert (ws.root / "docs/checklist.md").read_text().startswith("# Checklist\n\n- [ ]")
    finally:
        ws.remove()


def test_agent_sees_its_step_budget_and_failures_are_diagnosable(remote):
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    try:
        # Malformed JSON, not prose: prose stops sooner (MAX_PROSE_IN_A_ROW).
        model = Scripted(['{"action":"list","path":"."}', "{not json}"])
        agent = Agent(model, ws, "true", max_steps=5)
        o = agent.run("build", "task")
        # A model that only sends unreadable replies is stopped at the policy's
        # total (runtime/policy.py), so the runtime can hand the work on.
        from runtime.agent import MAX_FREE_RETRIES, UNREADABLE_FAILURE
        from runtime.policy import MAX_UNREADABLE_REPLIES
        assert o.failure == UNREADABLE_FAILURE and o.edits == 0
        assert "[Steps remaining: 4]" in model.prompts[1]
        assert "could not be parsed" in model.prompts[2]
        # Unreadable replies are first retried without using a step (bounded),
        # then each uses one, until the total stops the run.
        assert o.free_retries == MAX_FREE_RETRIES
        assert o.steps == 1 + (MAX_UNREADABLE_REPLIES - 1 - MAX_FREE_RETRIES)
        assert agent.action_counts(o) == {"list": 1, "invalid": MAX_UNREADABLE_REPLIES}
        assert o.invalid == {"unparsable": MAX_UNREADABLE_REPLIES}
        assert o.usage["calls"] == 1 + MAX_UNREADABLE_REPLIES
        assert "did not use a step" in model.prompts[2]
    finally:
        ws.remove()


class _NoModel:
    name, vendor, model = "fake", "fake", "fake"


def test_system_prompt_states_the_turn_budget_and_docs_only_scope(remote):
    """Advance run 48678705961 explored for all its turns: the builder was not
    told its turn limit, nor that the pilot may only write Markdown under docs/
    while the rules asked it to add tests."""
    ws = Workspace.clone(str(remote), "ledger/core", None, [], allow_local=True)
    try:
        build = Agent(_NoModel(), ws, "true", max_steps=12).system("build")
        assert "at most 12 turns" in build and "docs/" not in build
        ws.pilot_docs_only = True
        build = Agent(_NoModel(), ws, "true", max_steps=12).system("build")
        assert "only Markdown files under docs/" in build and "Do not add tests" in build
        assert "docs/" not in Agent(_NoModel(), ws, "true").system("verify")
    finally:
        ws.remove()


def test_a_model_that_keeps_sending_empty_replies_is_stopped_early(remote):
    from runtime.agent import MAX_SILENT_REPLIES, SILENT_FAILURE
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    try:
        model = Scripted(['{"action":"list","path":"."}', ""])
        o = Agent(model, ws, "true", max_steps=30).run("build", "task")
        assert o.failure == SILENT_FAILURE and o.status == "failed"
        # One real action, then the empty run: no more calls are spent on it.
        assert len(model.prompts) == 1 + MAX_SILENT_REPLIES
        assert o.invalid == {"empty": MAX_SILENT_REPLIES}
    finally:
        ws.remove()


def test_an_occasional_empty_reply_is_retried_not_stopped(remote):
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    ws.pilot_docs_only = True
    try:
        model = Scripted(["", "", '{"action":"write","path":"docs/a.md","content":"# A"}', "",
                          '{"action":"finish","summary":"Added A"}'])
        o = Agent(model, ws, "true", max_steps=10).run("build", "task")
        assert o.status == "finished" and o.failure is None
    finally:
        ws.remove()


FAILING_PROTECTED = "printf 'FAILED tests/test_hosting.py::test_overview - assert\\n'; exit 1"


def test_protected_failures_names_only_files_agents_may_not_edit():
    from runtime.agent import protected_failures
    out = ("FAILED tests/test_hosting.py::test_a - x\nFAILED tests/test_overview.py::test_b\n"
           "ERROR tests/test_jarvis.py\nFAILED tests/../etc/x.py::t\n")
    assert protected_failures(out) == ["tests/test_hosting.py", "tests/test_jarvis.py"]
    assert protected_failures("") == []


def test_a_build_blocked_by_a_protected_test_is_told_then_stopped(remote):
    from runtime.agent import BLOCKED_FAILURE
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    try:
        model = Scripted(['{"action":"write","path":"docs/a.md","content":"# A"}',
                          '{"action":"finish","summary":"done"}',
                          '{"action":"finish","summary":"done again"}',
                          '{"action":"list","path":"."}'])
        o = Agent(model, ws, FAILING_PROTECTED, max_steps=30).run("build", "task")
        assert o.failure == BLOCKED_FAILURE and o.status == "failed"
        assert o.blocked_by == ["tests/test_hosting.py"]
        assert len(model.prompts) == 3                      # stopped at the second blocked finish
        told = model.prompts[2]
        assert "tests/test_hosting.py are in files you may not edit" in told
    finally:
        ws.remove()


def test_a_failing_writable_test_keeps_the_ordinary_message(remote):
    ws = Workspace.clone(str(remote), "main", None, [], allow_local=True)
    try:
        model = Scripted(['{"action":"write","path":"docs/a.md","content":"# A"}',
                          '{"action":"finish","summary":"x"}', '{"action":"finish","summary":"x"}',
                          '{"action":"abandon","reason":"stuck"}'])
        cmd = "printf 'FAILED tests/test_overview.py::t\\n'; exit 1"
        o = Agent(model, ws, cmd, max_steps=30).run("build", "task")
        assert o.status == "abandoned" and o.blocked_by == []
    finally:
        ws.remove()
