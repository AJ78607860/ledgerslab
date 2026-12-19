"""Running approved Quadrahelm missions on connected repositories (#107 step 2).

Synthetic accounts and repositories only. No network: GitHub is a fake.
"""
import json

import pytest

from runtime import mission_records as mr
from runtime import mission_run as run
from runtime.budget import BudgetPolicy
from runtime.github_app import AppAuthError
from runtime.handover import task_digest
from runtime.quadrahelm_missions import SENT_NOTE, MissionsError, report
from tests.test_projects_and_start import missions as make
from tests.test_quadrahelm import server  # noqa: F401  (fixture)

KEY = b"k" * 40
ADMIN = 42
NOW = 1_800_000_000.0
MID = "ab" * 8


def issue(n, body="build the thing", author=9, state="open", pr=False):
    out = {"number": n, "id": 1000 + n, "title": f"Task {n}", "body": body, "state": state,
           "user": {"id": author, "login": "aj", "type": "User"}, "author_association": "OWNER",
           "labels": []}
    if pr:
        out["pull_request"] = {}
    return out


class Reader:
    """GET-only fake: path -> value. Records what was read."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def repo_path(self, full):
        owner, name = full.split("/", 1)
        return f"/repos/{owner}/{name}"

    def get(self, path):
        self.seen.append(path)
        for prefix, value in self.routes.items():
            if path.startswith(prefix):
                return value
        return None


def approved(**over):
    base = {"kind": "approved", "mission": MID, "installation": 7, "repository": "acme/app",
            "base_branch": "main", "checks": ["tests"], "weekly_usd": 40,
            "tasks": [{"issue": 14, "digest": "a" * 64, "author_id": 9, "cap_usd": 15}],
            "test_command": "npm test",
            "actor": "op"}
    base.update(over)
    return base


def as_comment(payload, author=ADMIN, key=KEY, at=NOW):
    return {"user": {"id": author}, "body": mr.comment(payload, key, issued_at=at)}


# ---- signed records -----------------------------------------------------------

def test_records_verify_only_trusted_signed_and_untampered():
    good = as_comment(approved())
    forged = as_comment(approved(mission="cd" * 8), key=b"x" * 40)
    stranger = as_comment(approved(mission="ef" * 8), author=99)
    tampered = as_comment(approved(mission="12" * 8))
    sealed = json.loads(tampered["body"].split("ledgerslab-mission ", 1)[1].rsplit(" -->", 1)[0])["enc"]
    flipped = sealed[:20] + ("A" if sealed[20] != "A" else "B") + sealed[21:]
    tampered["body"] = tampered["body"].replace(sealed, flipped)
    out = mr.read([good, forged, stranger, tampered], KEY, {ADMIN})
    assert list(out) == [MID] and out[MID]["stopped"] is False and out[MID]["weekly_usd"] == 40.0
    stop = as_comment({"kind": "stopped", "mission": MID, "actor": "op"}, at=NOW + 5)
    assert mr.read([good, stop], KEY, {ADMIN})[MID]["stopped"] is True


def test_records_refuse_out_of_range_payloads():
    for bad in (approved(repository="not a repo"), approved(base_branch="../x"), approved(checks=[]),
                approved(weekly_usd=0), approved(weekly_usd=5000), approved(tasks=[]),
                approved(tasks=[{"issue": 1, "digest": "nope", "author_id": 9, "cap_usd": 5}]),
                approved(tasks=[{"issue": 1, "digest": "a" * 64, "author_id": 9}]),            # no cap
                approved(tasks=[{"issue": 1, "digest": "a" * 64, "author_id": 9, "cap_usd": 41}]),
                approved(test_command="a\nb"), approved(mission="../../x"), approved(kind="merge")):
        with pytest.raises(mr.RecordError):
            mr.comment(bad, KEY)
    with pytest.raises(mr.RecordError):
        mr.comment(approved(), b"short")


def test_fetch_requires_a_locked_issue():
    with pytest.raises(mr.RecordError):
        mr.fetch(Reader({"/repos/o/r/issues/5": {"locked": False}}), "o/r", 5, KEY, {ADMIN})
    r = Reader({"/repos/o/r/issues/5/comments": [as_comment(approved())],
                "/repos/o/r/issues/5": {"locked": True}})
    assert MID in mr.fetch(r, "o/r", 5, KEY, {ADMIN})


def test_publisher_needs_full_configuration():
    assert mr.publisher_from_env({}, None) is None
    env = {"LEDGERSLAB_MISSIONS_ISSUE": "5", "LEDGERSLAB_CONTROL_KEY": "k" * 40,
           "LEDGERSLAB_CONTROL_PUBLISH_TOKEN": "tok-secret", "LEDGERSLAB_REPOSITORY": "o/r"}
    sent = []
    p = mr.publisher_from_env(env, lambda *a: (sent.append(a) or (201, b"")))
    p.publish(approved())
    assert "tok-secret" not in repr(p) and sent[0][1].endswith("/repos/o/r/issues/5/comments")
    assert "ledgerslab-mission" in json.loads(sent[0][3])["body"]


# ---- the runner's guards ------------------------------------------------------

ENV = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "schedule", "GITHUB_REF": "refs/heads/main",
       "GITHUB_REPOSITORY": "AJ/ledgerslab", "LEDGERSLAB_REPOSITORY": "AJ/ledgerslab",
       "GITHUB_WORKFLOW_REF": "AJ/ledgerslab/.github/workflows/missions.yml@refs/heads/main"}


def test_runner_runs_only_from_the_missions_workflow_on_main():
    run.verify_context(ENV)
    for k, v in (("GITHUB_REF", "refs/heads/staging"), ("GITHUB_EVENT_NAME", "issues"),
                 ("GITHUB_WORKFLOW_REF", "AJ/ledgerslab/.github/workflows/ledgerslab.yml@refs/heads/main"),
                 ("GITHUB_ACTIONS", "")):
        with pytest.raises(AppAuthError):
            run.verify_context({**ENV, k: v})


def config(env=None):
    return run.MissionConfig({"LEDGERSLAB_REPOSITORY": "AJ/ledgerslab", "LEDGERSLAB_MISSIONS_ISSUE": "5",
                              "LEDGERSLAB_CONTROL_KEY": "k" * 40, "LEDGERSLAB_CONTROL_TRUSTED_IDS": str(ADMIN),
                              "LEDGERSLAB_APP_ID": "1", "LEDGERSLAB_APP_PRIVATE_KEY": "pem", **(env or {})})


def test_config_refuses_gaps():
    config()
    for k in ("LEDGERSLAB_MISSIONS_ISSUE", "LEDGERSLAB_CONTROL_KEY", "LEDGERSLAB_CONTROL_TRUSTED_IDS",
              "LEDGERSLAB_APP_ID"):
        with pytest.raises(ValueError):
            config({k: ""})


def records_reader(*comments):
    return Reader({"/repos/AJ/ledgerslab/issues/5/comments": list(comments),
                   "/repos/AJ/ledgerslab/issues/5": {"locked": True}})


def test_record_for_checks_mission_task_stop_and_staging():
    cfg = config()
    rec, task = run.record_for(cfg, records_reader(as_comment(approved())), MID, 14)
    assert rec["repository"] == "acme/app" and task["digest"] == "a" * 64
    with pytest.raises(mr.RecordError):
        run.record_for(cfg, records_reader(as_comment(approved())), MID, 15)       # not approved
    stop = as_comment({"kind": "stopped", "mission": MID, "actor": "op"}, at=NOW + 1)
    with pytest.raises(mr.RecordError):
        run.record_for(cfg, records_reader(as_comment(approved()), stop), MID, 14)
    with pytest.raises(mr.RecordError):
        run.record_for(cfg, records_reader(as_comment(approved(base_branch="staging"))), MID, 14)


def test_project_budget_and_test_command():
    rec = mr.validate(approved(issued_at=NOW))
    p = run.project_for(rec, "sha256:" + "0" * 64)
    assert (p.repository, p.base_branch, p.checks, p.test_command) == ("acme/app", "main", frozenset({"tests"}), "npm test")
    with pytest.raises(ValueError):
        run.project_for(rec, "latest")
    image = "sha256:" + "0" * 64
    assert run.project_for(dict(rec, test_command=None), image).test_command == run.CI_ONLY
    for missing in (None, ""):          # third-party code never runs on the runner itself
        with pytest.raises(ValueError):
            run.project_for(rec, missing)
    assert run.weekly_cap(rec, BudgetPolicy(None, {}, None, None, 250)) == 40.0
    assert run.weekly_cap(dict(rec, weekly_usd=500.0), BudgetPolicy(None, {}, None, None, 250)) == 250
    assert run.policy_for(rec, None).weekly_cap == 40.0


class App:
    def __init__(self, perms=None, repos=("acme/app",), reader=None):
        self.perms = perms or {"contents": "write", "pull_requests": "write", "issues": "write"}
        self.repos, self.reader = repos, reader

    def installations(self):
        return [{"id": 7, "permissions": self.perms, "account": {"login": "acme"}}]

    def installation_repositories(self, inst):
        return [{"full_name": r} for r in self.repos]

    def readonly_token(self, inst, repository=None):
        return self.reader


def test_installation_must_include_the_repository_with_write_scopes(monkeypatch):
    monkeypatch.setattr(run, "select_installation", lambda app, iid: app.installations()[0])
    rec = mr.validate(approved(issued_at=NOW))
    assert run.installation_for(App(), rec)["id"] == 7
    with pytest.raises(AppAuthError):
        run.installation_for(App(perms={"contents": "read"}), rec)
    with pytest.raises(AppAuthError):
        run.installation_for(App(repos=("acme/other",)), rec)


def test_discover_lists_open_issue_tasks_of_unstopped_missions(monkeypatch):
    monkeypatch.setattr(run, "select_installation", lambda app, iid: app.installations()[0])
    target = Reader({"/repos/acme/app/issues/14": issue(14), "/repos/acme/app/issues/15": issue(15, state="closed")})
    good = [{"issue": 14, "digest": task_digest("acme/app", issue(14)), "author_id": 9, "cap_usd": 5}]
    other = approved(mission="cd" * 8, tasks=[{"issue": 15, "digest": task_digest("acme/app", issue(15)),
                                               "author_id": 9, "cap_usd": 5}])
    stopped = approved(mission="ef" * 8)
    reader = records_reader(as_comment(approved(tasks=good)), as_comment(other),
                            as_comment(stopped), as_comment({"kind": "stopped", "mission": "ef" * 8, "actor": "op"}))
    got = run.discover(config(), reader, app_factory=lambda: App(reader=target))
    assert got == [{"mission": MID, "issue": 14, "repository": "acme/app"}]
    assert run.discover(config(), reader, app_factory=lambda: App(reader=target), stopped=True) == []


def test_cli_does_nothing_while_switched_off(monkeypatch, capsys):
    from runtime.__main__ import main
    monkeypatch.setenv("LEDGERSLAB", json.dumps({"on": False}))
    for k, v in {"LEDGERSLAB_REPOSITORY": "AJ/ledgerslab", "LEDGERSLAB_MISSIONS_ISSUE": "5",
                 "LEDGERSLAB_CONTROL_KEY": "k" * 40, "LEDGERSLAB_CONTROL_TRUSTED_IDS": "42",
                 "LEDGERSLAB_APP_ID": "1", "LEDGERSLAB_APP_PRIVATE_KEY": "pem"}.items():
        monkeypatch.setenv(k, v)
    assert main(["--state", ":memory:", "missions", "--discover"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"] == []
    assert main(["--state", ":memory:", "missions", "--mission", MID, "--issue", "14"]) == 0
    assert json.loads(capsys.readouterr().out)["switched_off"] is True


# ---- the Tower: Go sends a fingerprinted record; progress and report -----------

class Broker:
    def __init__(self, reader):
        self.r = reader

    def reader(self, iid, repo):
        return self.r


def ready_tower(tmp_path, routes, publish):
    m, _, _ = make(tmp_path)
    m._broker = Broker(Reader(routes))
    m.executor = type("P", (), {"publish": staticmethod(publish)})()
    m.set_project(7, "acme/app", {"enabled": True, "weekly_usd": 30, "test_command": "npm test", "base_branch": "main"}, "op")
    return m


RULES = [{"type": "pull_request", "ruleset_id": 1,
          "parameters": {"required_approving_review_count": 1, "dismiss_stale_reviews_on_push": True,
                         "require_last_push_approval": True}},
         {"type": "required_status_checks", "ruleset_id": 1,
          "parameters": {"required_status_checks": [{"context": "tests", "integration_id": 15368}]}}]
RULESET = {"/repos/acme/app/rulesets/1": {"enforcement": "active", "current_user_can_bypass": "never",
                                          "bypass_actors": []}}


def test_go_sends_a_record_fingerprinting_each_issue(tmp_path):
    sent = []
    m = ready_tower(tmp_path, {**RULESET, "/repos/acme/app/rules/branches/main": RULES,
                               "/repos/acme/app/issues/14": issue(14), "/repos/acme/app/issues/12": issue(12, pr=True)},
                    sent.append)
    plan = m.plan(None, "acme/app", "clear the backlog then build", "op")
    out = m.start(7, plan["mission"], None, "op")
    assert out["execution"] == SENT_NOTE
    [rec] = sent
    assert rec["repository"] == "acme/app" and rec["checks"] == ["tests"] and rec["weekly_usd"] == 30.0
    assert rec["tasks"] == [{"issue": 14, "digest": task_digest("acme/app", issue(14)), "author_id": 9,
                             "cap_usd": 15.0}]
    assert out["skipped"] == [{"task": "t1", "issue": 12, "why": mr.ineligible(issue(12, pr=True))}]
    assert rec["test_command"] == "npm test"                         # the PR (#12) is not built by missions
    mr.comment(rec, KEY)                                             # and it is a valid record


def test_go_refuses_an_unprotected_branch_and_reverts_on_send_failure(tmp_path):
    m = ready_tower(tmp_path, {"/repos/acme/app/rules/branches/main": [],
                               "/repos/acme/app/issues/14": issue(14)}, lambda r: None)
    m.set_project(7, "acme/app", {"base_branch": "main"}, "op")
    plan = m.plan(None, "acme/app", "build", "op")
    with pytest.raises(MissionsError) as e:
        m.start(7, plan["mission"], None, "op")
    assert e.value.status == 409 and "required checks" in str(e.value)

    def boom(record):
        raise RuntimeError("down")
    (tmp_path / "b").mkdir()
    m2 = ready_tower(tmp_path / "b", {**RULESET, "/repos/acme/app/rules/branches/main": RULES,
                                      "/repos/acme/app/issues/14": issue(14)}, boom)
    m2.set_project(7, "acme/app", {"base_branch": "main"}, "op")
    plan = m2.plan(None, "acme/app", "build", "op")
    with pytest.raises(MissionsError) as e:
        m2.start(7, plan["mission"], None, "op")
    assert e.value.status == 502 and m2.get(7, plan["mission"])["state"] == "planned"


def test_progress_reads_the_repository_and_reports(tmp_path):
    sent = []
    pr_open = {"number": 77, "state": "open", "draft": False, "html_url": "https://github.com/acme/app/pull/77"}
    routes = {**RULESET, "/repos/acme/app/rules/branches/main": RULES, "/repos/acme/app/issues/14": issue(14),
              "/repos/acme/app/pulls?state=all": [pr_open]}
    m = ready_tower(tmp_path, routes, sent.append)
    m.set_project(7, "acme/app", {"base_branch": "main"}, "op")
    plan = m.plan(None, "acme/app", "build", "op")
    m.start(7, plan["mission"], None, "op")
    got = m.get(7, plan["mission"])
    [p] = got["progress"]
    assert {k: p[k] for k in ("issue", "title", "status", "pr")} == {
        "issue": 14, "title": "Task 14", "status": "waiting_for_merge",
        "pr": {"number": 77, "url": pr_open["html_url"]}}
    assert p["now"].startswith("Waiting for you") and p["spend_usd"] is None
    assert got["report"]["finished"] is True and got["report"]["waiting"] == 1
    assert report([{"status": "building"}])["finished"] is False
    assert report([{"status": "merged"}, {"status": "closed"}])["merged"] == 1


def test_stop_sends_a_stop_record(tmp_path):
    sent = []
    m = ready_tower(tmp_path, {**RULESET, "/repos/acme/app/rules/branches/main": RULES,
                               "/repos/acme/app/issues/14": issue(14)}, sent.append)
    m.set_project(7, "acme/app", {"base_branch": "main"}, "op")
    plan = m.plan(None, "acme/app", "build", "op")
    m.start(7, plan["mission"], None, "op")
    m.stop(7, plan["mission"], "op")
    assert sent[-1] == {"kind": "stopped", "mission": plan["mission"], "actor": "op"}


# ---- spend, steps, lessons, suggest, remove (approved screens, 17 Dec 2026) ----

from runtime.quadrahelm_missions import steps_for  # noqa: E402


def test_steps_and_now_line_follow_the_runner_and_the_repository():
    s = steps_for({"status": "reviewing"}, {"stage": "review:1", "vendor": "openai", "spend_usd": 1.5})
    assert [x["state"] for x in s["steps"]] == ["done", "now", "next", "next", "next"]
    assert s["now"] == "A different AI is reviewing the change (GPT)" and s["spend_usd"] == 1.5
    assert steps_for({"status": "waiting_for_merge"}, {})["now"].startswith("Waiting for you")
    assert all(x["state"] == "done" for x in steps_for({"status": "merged"}, {})["steps"])
    assert steps_for({"status": "building"}, {})["now"] == "Building the change"
    assert "waiting for you" in steps_for({"status": "needs_you"}, {"stage": "ready"})["now"]


def seeded_ledger(path):
    import sqlite3 as sq
    from runtime.store import Store
    Store(str(path))                                   # the runner's schema
    db = sq.connect(str(path))
    db.execute("INSERT INTO tasks(key, stage, needs_human, created_at, updated_at) VALUES "
               "('acme/app#14','merge:ready',0,?,?)", (NOW, NOW))
    db.execute("INSERT INTO spend(ts, day, provider, model, task, reserved_usd, actual_usd, status) VALUES "
               "(?, 'd', 'openrouter', 'm', 'acme/app#14', 2.0, 1.25, 'ok')", (NOW,))
    db.execute("INSERT INTO touches(key, peer, vendor, stage, ts) VALUES ('acme/app#14','p','xai','review:2',?)", (NOW,))
    db.commit()
    db.close()


def test_spend_and_needs_you_come_from_the_runners_ledger(tmp_path):
    sent = []
    pr_open = {"number": 77, "state": "open", "draft": False, "html_url": "u"}
    m = ready_tower(tmp_path, {**RULESET, "/repos/acme/app/rules/branches/main": RULES, "/repos/acme/app/issues/14": issue(14),
                               "/repos/acme/app/pulls?state=all": [pr_open]}, sent.append)
    seeded_ledger(tmp_path / "ledger.db")
    m.ledger = str(tmp_path / "ledger.db")
    m.clock = lambda: NOW + 60
    plan = m.plan(None, "acme/app", "build", "op")
    m.start(7, plan["mission"], None, "op")
    got = m.get(7, plan["mission"])
    assert got["spend_usd"] == 1.25 and got["progress"][0]["spend_usd"] == 1.25
    [p] = m.projects()
    assert p["needs_you"] == 1 and p["spent_week_usd"] == 1.25
    m.ledger = str(tmp_path / "missing.db")
    assert m.projects()[0]["spent_week_usd"] is None             # not reported: not zero


def test_lessons_are_read_from_the_repositorys_own_memory_issue(tmp_path):
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"text": "Set the simulator first", "kind": "failure",
                                                   "evidence": {"issue": 14}}).encode()).decode().rstrip("=")
    other = base64.urlsafe_b64encode(json.dumps({"text": "x", "evidence": {"issue": 99}}).encode()).decode().rstrip("=")
    comments = [{"user": {"login": "ll-app[bot]"}, "body": f"<!-- ll-lesson-v1 {payload} {'a' * 64} -->"},
                {"user": {"login": "someone"}, "body": f"<!-- ll-lesson-v1 {payload} {'a' * 64} -->"},
                {"user": {"login": "ll-app[bot]"}, "body": f"<!-- ll-lesson-v1 {other} {'a' * 64} -->"}]
    m = ready_tower(tmp_path, {"/repos/acme/app/issues?labels=ll-memory": [{"number": 3}],
                               "/repos/acme/app/issues/3/comments": comments}, lambda r: None)
    m.app_slug = "ll-app"
    assert m.lessons(7, "acme/app", [14]) == [{"text": "Set the simulator first", "kind": "failure"}]


def test_suggest_needs_the_switch_and_remove_stops_missions(tmp_path):
    m = ready_tower(tmp_path, {**RULESET, "/repos/acme/app/rules/branches/main": RULES, "/repos/acme/app/issues/14": issue(14)},
                    lambda r: None)
    with pytest.raises(MissionsError):
        m.suggest(7, "acme/app", "op")
    m.set_project(7, "acme/app", {"propose_tasks": True}, "op")
    planned = m.suggest(7, "acme/app", "op")
    assert m.get(7, planned["mission"])["state"] == "planned"        # nothing runs without Go
    m.start(7, planned["mission"], None, "op")
    out = m.remove(7, "acme/app", "op")
    assert out["missions_stopped"] == 1 and out["settings"]["enabled"] is False
    assert m.get(7, planned["mission"])["state"] == "stopped"
    assert m.projects()[0]["start_blocked"]


def test_new_project_routes_are_operator_only(server):
    from tests.test_quadrahelm import _call
    base, cookie = server
    anon = {"Content-Type": "application/json", "X-Requested-With": "ledgerslab-admin"}
    for path in ("/api/quadrahelm/projects/suggest", "/api/quadrahelm/projects/remove"):
        assert _call(base, path, "POST", b'{}', anon)[0] == 401
