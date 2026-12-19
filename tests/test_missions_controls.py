"""Controls on Quadrahelm missions, from the independent QA review of PR #112.

Budget across runs, private records, stops that reach the runner, tasks the
runner will accept, branch rules checked at Go. Synthetic data only.
"""
import json
import sqlite3

import pytest

from runtime import mission_records as mr
from runtime import mission_run as run
from runtime.caliber import issue_queue_blocked
from runtime.handover import Journal, task_digest
from runtime.quadrahelm_missions import MissionsError
from tests.test_missions_runner import (KEY, MID, NOW, RULES, RULESET, App, Reader, approved,
                                        as_comment, config, issue, ready_tower, records_reader)

SECRET = b"s" * 40
LOGIN = "ll-app[bot]"


def routes(**extra):
    return {**RULESET, "/repos/acme/app/rules/branches/main": RULES,
            "/repos/acme/app/issues/14": issue(14), **extra}


# ---- records are private ------------------------------------------------------

def test_records_on_a_public_issue_name_only_the_mission():
    body = mr.comment(approved(), KEY, issued_at=NOW)
    assert body.splitlines()[0] == f"Mission {MID} approved"
    for secret in ("acme", "main", "npm test", "tests", '"issue"', "weekly"):
        assert secret not in body
    assert mr.read([{"user": {"id": 42}, "body": body}], KEY, {42})[MID]["repository"] == "acme/app"
    other_key = mr.read([{"user": {"id": 42}, "body": body}], b"z" * 40, {42})
    assert other_key == {}                       # undecryptable: ignored, never trusted


def test_publisher_and_runner_read_the_same_repository():
    env = {"LEDGERSLAB_REPOSITORY": "AJ/ledgerslab", "LEDGERSLAB_CONTROL_REPOSITORY": "AJ/control"}
    assert mr.missions_repository(env) == "AJ/control"
    assert config({"LEDGERSLAB_CONTROL_REPOSITORY": "AJ/control"}).repository == "AJ/control"
    assert mr.missions_repository({"LEDGERSLAB_REPOSITORY": "AJ/ledgerslab"}) == "AJ/ledgerslab"


# ---- the runner accepts only what it can build ----------------------------------

def test_ineligible_issues_are_named_with_a_reason():
    ok = issue(14)
    assert mr.ineligible(ok) is None
    bot = dict(ok, user={"id": 9, "type": "Bot"})
    outsider = dict(ok, author_association="CONTRIBUTOR")
    held = dict(ok, labels=[{"name": "needs-human"}])
    for bad in (dict(ok, number=8), bot, outsider, held, dict(ok, body="x" * 8001),
                issue(14, state="closed"), issue(14, pr=True)):
        assert mr.ineligible(bad)
    assert "needs-human" in mr.ineligible(held)


def test_mission_tasks_need_no_queue_labels_but_holds_still_apply():
    ok = issue(14)
    assert issue_queue_blocked(ok) is True                         # Ledger's Lab's own queue
    assert issue_queue_blocked(ok, require_labels=False) is False   # a signed mission task
    assert issue_queue_blocked(dict(ok, labels=[{"name": "hold"}]), require_labels=False) is True


def test_discover_drops_changed_and_ineligible_tasks(monkeypatch):
    monkeypatch.setattr(run, "select_installation", lambda app, iid: app.installations()[0])
    edited = dict(issue(16), body="something else now")
    target = Reader({"/repos/acme/app/issues/14": issue(14), "/repos/acme/app/issues/15": issue(15, author=9) | {"number": 8},
                     "/repos/acme/app/issues/16": edited})
    tasks = [{"issue": 14, "digest": task_digest("acme/app", issue(14)), "author_id": 9, "cap_usd": 5},
             {"issue": 15, "digest": "c" * 64, "author_id": 9, "cap_usd": 5},
             {"issue": 16, "digest": task_digest("acme/app", issue(16)), "author_id": 9, "cap_usd": 5}]
    got = run.discover(config(), records_reader(as_comment(approved(tasks=tasks))),
                       app_factory=lambda: App(reader=target))
    assert [t["issue"] for t in got] == [14]
    assert run.task_status(mr.validate(approved(tasks=tasks, issued_at=NOW)), edited, tasks[2]) == \
        "changed since approval"


# ---- the week's spend carries across runs ------------------------------------------

class Repo:
    """A repository's issue comments, with times, for signed journals."""

    def __init__(self):
        self.repo, self.base, self.comments, self.at = "acme/app", "/repos/acme/app", {}, NOW

    def write(self, method, path, body):
        n = int(path.split("/")[2])
        from datetime import datetime, timezone
        stamp = datetime.fromtimestamp(self.at, timezone.utc).isoformat().replace("+00:00", "Z")
        self.comments.setdefault(n, []).append({"user": {"login": LOGIN}, "body": body["body"],
                                                "created_at": stamp})

    def get(self, path):
        n = int(path.split("/issues/")[1].split("/")[0])
        page = int(path.rsplit("page=", 1)[1])
        return self.comments.get(n, [])[(page - 1) * 100:page * 100]


def test_week_spend_comes_from_signed_journals_across_runs():
    gh, digest = Repo(), "d" * 64
    j = Journal(gh, 14, digest, LOGIN, SECRET)
    gh.at = NOW - 8 * 86400                                       # last week: not counted
    j.write({"action": "passed", "usd": 9.0})
    gh.at = NOW - 3600
    j.write({"action": "start"})
    j.write({"action": "rejected", "usd": 2.5})
    j.write({"action": "start"})                                  # crashed: no signed cost
    rec = {"tasks": [{"issue": 14, "digest": digest}]}
    # The crash is charged at the task's average signed stage cost ((9 + 2.5) / 2).
    assert run.week_spend(gh, [rec, rec], LOGIN, SECRET, NOW - 7 * 86400) == 2.5 + 5.75
    forged = Journal(gh, 14, digest, LOGIN, b"x" * 40)
    forged.write({"action": "passed", "usd": -100.0})             # wrong key: ignored
    assert run.week_spend(gh, [rec], LOGIN, SECRET, NOW - 7 * 86400) == 2.5 + 5.75


def test_runner_refuses_bad_arguments(monkeypatch, capsys, tmp_path):
    from runtime.__main__ import main
    for k, v in {"LEDGERSLAB": json.dumps({"on": True}), "LEDGERSLAB_REPOSITORY": "AJ/ledgerslab",
                 "LEDGERSLAB_MISSIONS_ISSUE": "5", "LEDGERSLAB_CONTROL_KEY": "k" * 40,
                 "LEDGERSLAB_CONTROL_TRUSTED_IDS": "42", "LEDGERSLAB_APP_ID": "1",
                 "LEDGERSLAB_APP_PRIVATE_KEY": "pem", "LEDGERSLAB_PAID_CALLS": "enabled"}.items():
        monkeypatch.setenv(k, v)
    for k in ("LEDGERSLAB_STOP", "LEDGERSLAB_CONTROL_ISSUE", "LEDGERSLAB_CONTROL_DB",
              "LEDGERSLAB_CONTROL_REQUIRED"):
        monkeypatch.delenv(k, raising=False)
    state = str(tmp_path / "l.db")
    for argv in (["--state", state, "missions", "--mission", MID],
                 ["--state", state, "missions", "--mission", MID, "--issue", "14", "--max-steps", "99"],
                 ["--state", ":memory:", "missions", "--mission", MID, "--issue", "14"]):
        assert main(argv) == 2
        assert "error" in json.loads(capsys.readouterr().out)
    monkeypatch.setenv("LEDGERSLAB_CONTROL_REQUIRED", "true")       # controls unreadable: blocked
    assert main(["--state", state, "missions", "--discover"]) == 0
    assert json.loads(capsys.readouterr().out)["tasks"] == []


# ---- Go checks what the runner checks -------------------------------------------------

def test_go_refuses_staging_third_party_checks_and_classic_protection(tmp_path):
    m = ready_tower(tmp_path, routes(), lambda r: None)
    plan = m.plan(None, "acme/app", "build", "op")
    settings = {"weekly_usd": 30.0, "base_branch": "staging"}
    with pytest.raises(MissionsError) as e:
        m._approval(7, "acme/app", plan["mission"], plan["plan"], plan["plan"]["tasks"], settings, "op")
    assert e.value.status == 409 and "staging" in str(e.value)

    third_party = json.loads(json.dumps(RULES))
    third_party[1]["parameters"]["required_status_checks"][0]["integration_id"] = 999
    classic = [dict(r, ruleset_id=None) for r in RULES]
    for i, rules in enumerate((third_party, classic)):
        (tmp_path / str(i)).mkdir()
        m = ready_tower(tmp_path / str(i), routes(**{"/repos/acme/app/rules/branches/main": rules}),
                        lambda r: None)
        plan = m.plan(None, "acme/app", "build", "op")
        with pytest.raises(MissionsError) as e:
            m.start(7, plan["mission"], None, "op")
        assert e.value.status == 409 and "ruleset" in str(e.value)
        assert m.get(7, plan["mission"])["state"] == "planned"


def test_per_task_cap_is_signed_and_never_above_the_weekly_budget(tmp_path):
    sent = []
    m = ready_tower(tmp_path, routes(), sent.append)
    m.set_project(7, "acme/app", {"weekly_usd": 10}, "op")
    plan = m.plan(None, "acme/app", "build", "op")
    m.start(7, plan["mission"], None, "op")
    assert sent[0]["tasks"][0]["cap_usd"] == 10.0                 # a build caps at 15, the week at 10


# ---- stops reach the runner ------------------------------------------------------------

def started(tmp_path, publish):
    m = ready_tower(tmp_path, routes(), publish)
    plan = m.plan(None, "acme/app", "build", "op")
    m.start(7, plan["mission"], None, "op")
    return m, plan["mission"]


def test_a_stop_that_cannot_be_sent_leaves_the_mission_running(tmp_path):
    sent, fail = [], [False]

    def publish(record):
        if fail[0]:
            raise RuntimeError("down")
        sent.append(record)
    m, mid = started(tmp_path, publish)
    fail[0] = True
    with pytest.raises(MissionsError) as e:
        m.stop(7, mid, "op")
    assert e.value.status == 502 and m.get(7, mid)["state"] == "active"
    fail[0] = False
    assert m.stop(7, mid, "op")["state"] == "stopped"            # pressing Stop again works
    assert sent[-1]["kind"] == "stopped"


def test_emergency_stop_and_pause_send_signed_stops(tmp_path):
    sent = []
    m, mid = started(tmp_path, sent.append)
    assert m.stop_all("administrator") == 1
    assert sent[-1] == {"kind": "stopped", "mission": mid, "actor": "administrator"}
    (tmp_path / "p").mkdir()
    sent2 = []
    m2, mid2 = started(tmp_path / "p", sent2.append)
    m2.set_project(7, "acme/app", {"paused": True}, "op")
    assert sent2[-1]["kind"] == "stopped" and m2.get(7, mid2)["state"] == "stopped"


def test_emergency_stop_reports_stops_it_could_not_send(tmp_path):
    def publish(record):
        if record["kind"] == "stopped":
            raise RuntimeError("down")
    m, mid = started(tmp_path, publish)
    with pytest.raises(RuntimeError):
        m.stop_all("administrator")
    assert m.get(7, mid)["state"] == "active"


# ---- progress names a task that won't run ----------------------------------------------

def test_progress_shows_a_task_changed_since_approval(tmp_path):
    r = routes()
    m = ready_tower(tmp_path, r, lambda rec: None)
    plan = m.plan(None, "acme/app", "build", "op")
    m.start(7, plan["mission"], None, "op")
    m._broker.r.routes["/repos/acme/app/issues/14"] = dict(issue(14), body="now do something else")
    [p] = m.get(7, plan["mission"])["progress"]
    assert p["status"] == "held" and p["now"].startswith("Not running: changed since approval")


def test_week_spend_in_the_tower_matches_the_repository_exactly(tmp_path):
    from runtime.store import Store
    m = ready_tower(tmp_path, routes(), lambda r: None)
    path = tmp_path / "ledger.db"
    Store(str(path))
    db = sqlite3.connect(str(path))
    for task, usd in (("acme/my_app#1", 1.0), ("acme/myxapp#1", 5.0)):
        db.execute("INSERT INTO spend(ts, day, provider, model, task, reserved_usd, actual_usd, status) "
                   "VALUES (?, 'd', 'openrouter', 'm', ?, ?, ?, 'ok')", (NOW, task, usd, usd))
    db.commit()
    db.close()
    m.ledger, m.clock = str(path), (lambda: NOW + 60)
    assert m._ledger([], "acme/my_app")["week_usd"] == 1.0


# ---- second QA pass --------------------------------------------------------------

def test_a_failed_go_is_withdrawn_and_cannot_be_resent(tmp_path):
    sent, fail = [], {"approved"}

    def publish(record):
        if record["kind"] in fail:
            raise RuntimeError("timeout after the write")
        sent.append(record)
    m = ready_tower(tmp_path, routes(), publish)
    plan = m.plan(None, "acme/app", "build", "op")
    with pytest.raises(MissionsError) as e:
        m.start(7, plan["mission"], None, "op")
    assert e.value.status == 502 and "withdrawn" in str(e.value)
    assert sent == [{"kind": "stopped", "mission": plan["mission"], "actor": "op"}]
    assert m.get(7, plan["mission"])["state"] == "stopped"

    (tmp_path / "b").mkdir()
    sent2, fail2 = [], {"approved", "stopped"}

    def publish2(record):
        if record["kind"] in fail2:
            raise RuntimeError("down")
        sent2.append(record)
    m2 = ready_tower(tmp_path / "b", routes(), publish2)
    plan2 = m2.plan(None, "acme/app", "build", "op")
    with pytest.raises(MissionsError):
        m2.start(7, plan2["mission"], None, "op")
    assert m2.get(7, plan2["mission"])["state"] == "planned"
    fail2.clear()
    with pytest.raises(MissionsError) as e:
        m2.start(7, plan2["mission"], None, "op")               # no second, different approval
    assert e.value.status == 409
    m2.stop(7, plan2["mission"], "op")                            # a stop is sent though it was planned
    assert sent2 == [{"kind": "stopped", "mission": plan2["mission"], "actor": "op"}]


def test_discover_skips_a_deleted_issue_and_keeps_the_rest(monkeypatch):
    from runtime.github_app import AppAuthError

    class Gone(Reader):
        def get(self, path):
            if path.endswith("/issues/15"):
                raise AppAuthError("GitHub GET returned HTTP 404")
            return super().get(path)
    monkeypatch.setattr(run, "select_installation", lambda app, iid: app.installations()[0])
    tasks = [{"issue": 15, "digest": "c" * 64, "author_id": 9, "cap_usd": 5},
             {"issue": 14, "digest": task_digest("acme/app", issue(14)), "author_id": 9, "cap_usd": 5}]
    target = Gone({"/repos/acme/app/issues/14": issue(14)})
    got = run.discover(config(), records_reader(as_comment(approved(tasks=tasks))),
                       app_factory=lambda: App(reader=target))
    assert [t["issue"] for t in got] == [14]


def test_week_spend_charges_a_crash_like_the_handover_and_pairs_across_the_window():
    gh, digest = Repo(), "e" * 64
    j = Journal(gh, 14, digest, LOGIN, SECRET)
    start = lambda n, head="h": {"action": "start", "stage": "ready", "attempt": n, "vendor": "x",
                                 "peer": "p", "head": head}
    gh.at = NOW - 8 * 86400
    j.write(start(1, "a"))                                         # started last week...
    gh.at = NOW - 3600
    j.write({**start(1, "a"), "action": "passed", "usd": 3.0})     # ...settled this week
    j.write(start(1, "b"))
    j.write({**start(1, "b"), "action": "passed", "usd": 3.0})
    j.write(start(1, "c"))                                         # crashed: no signed result
    rec = {"tasks": [{"issue": 14, "digest": digest}]}
    # Handover charges the crash at the average stage cost ($3), not $0.50, and
    # the old start does not cancel the new crash.
    assert run.week_spend(gh, [rec], LOGIN, SECRET, NOW - 7 * 86400) == 9.0


def test_a_stopped_mission_halts_before_the_next_stage():
    from runtime.live_pilot import PilotRunner
    runner = PilotRunner.__new__(PilotRunner)
    runner.mission, runner.mission_live = True, (lambda: False)
    runner.digest, runner.author_ids = "d" * 64, {9}

    class G:
        base = "/repos/acme/app"

        def get(self, path):
            return [] if "labels" in path or "comments" in path else issue(14)
    runner.gh = G()
    runner.store = type("S", (), {"stopped": staticmethod(lambda: False)})()
    import runtime.live_pilot as lp
    orig = lp.approved_issue
    lp.approved_issue = lambda *a: issue(14)
    try:
        from runtime.github_app import AppAuthError
        with pytest.raises(AppAuthError):
            runner.check_live(type("T", (), {"issue": 14, "pr": None})())
    finally:
        lp.approved_issue = orig
