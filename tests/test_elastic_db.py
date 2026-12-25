"""Shared elastic queue (runtime/elastic_db.py): the same contract on SQLite and
on Postgres, so workers on many machines behave exactly like workers on one.

The Postgres half runs when LEDGERSLAB_TEST_PG_URL names a throwaway database
(its tables are dropped and recreated); without it those cases are skipped.
No model calls, no network beyond that database.
"""
from __future__ import annotations

import os
import threading

import pytest

from runtime import elastic_db as edb
from runtime.elastic import (BUILD, CANCELLED, CHECK_ROLES, DONE, PASS, REDTEAM, REJECT, REVIEW,
                             ROLES, VERIFY, ElasticQueue, size_team, worker_loop)
from runtime.elastic_db import LedgeredQueue, PgStore, WeeklyLedger, open_queue, translate, week_of
from runtime.store import StaleLease, Store

PG_URL = os.environ.get("LEDGERSLAB_TEST_PG_URL")
SHA = "a" * 40          # the immutable candidate a passing build names (#250 R1-F4)
TABLES = ("elastic_tasks", "elastic_subtasks", "elastic_touches", "elastic_agents", "elastic_week",
          "elastic_reservations", "stops", "audit", "worker_runs")
BACKENDS = ["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(
    not PG_URL, reason="set LEDGERSLAB_TEST_PG_URL to a throwaway Postgres database"))]


class Clock:
    def __init__(self, t=1_800_000_000.0):  # a Friday: weeks start on Monday
        self.t = t
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            return self.t

    def advance(self, s):
        with self._lock:
            self.t += s


def issue(items, budget=8):
    return {"title": "t", "body": f"Budget: ${budget}\n" + "\n".join(f"- {i}" for i in items),
            "labels": []}


def plan_for(n, budget=8, task="T"):
    return size_team(issue([f"item {i} in `a/f{i}.py`" for i in range(1, n + 1)], budget),
                     task_key=task, slots=50, weekly_remaining_usd=None,
                     reserve_per_agent_usd=0.1)


class Backend:
    """Opens stores on one shared database, one per simulated machine."""

    def __init__(self, kind, tmp_path, clock):
        self.kind, self.clock = kind, clock
        self.path = str(tmp_path / "elastic.db")
        if kind == "postgres":
            import psycopg
            with psycopg.connect(PG_URL, autocommit=True) as c:
                for t in TABLES:
                    c.execute(f"DROP TABLE IF EXISTS {t} CASCADE")

    def store(self, ttl=60):
        if self.kind == "sqlite":
            return Store(self.path, clock=self.clock, lease_ttl=ttl)
        return PgStore(PG_URL, clock=self.clock, lease_ttl=ttl)

    def queue(self, ttl=60, attempts=3, cap=None):
        store = self.store(ttl)
        if cap is None:
            return ElasticQueue(store, max_attempts=attempts)
        return LedgeredQueue(store, WeeklyLedger(store, cap), max_attempts=attempts)


@pytest.fixture(params=BACKENDS)
def backend(request, tmp_path):
    return Backend(request.param, tmp_path, Clock())


def drive(q, task="T", vendors=("v1", "v2", "v3", "v4"), spent=0.01):
    for role, vendor in zip(ROLES, vendors):
        c = q.claim("a-" + vendor, vendor, vendor + "/m", task=task, reserve_usd=0.1)
        assert c and c.role == role
        q.complete(c, PASS, spent_usd=spent, branch="b",
                   head_sha=SHA)


# -- the dialect ---------------------------------------------------------------
def test_sqlite_statements_are_spelt_for_postgres():
    assert translate("SELECT 1 FROM stops WHERE scope IN (?,?)") == \
        "SELECT 1 FROM stops WHERE scope IN (%s,%s)"
    assert translate("SELECT scope FROM stops WHERE scope LIKE 'task:%'") == \
        "SELECT scope FROM stops WHERE scope LIKE 'task:%%'"
    s = translate("INSERT OR IGNORE INTO elastic_subtasks(task) VALUES (?)")
    assert s == "INSERT INTO elastic_subtasks(task) VALUES (%s) ON CONFLICT DO NOTHING"
    s = translate("INSERT OR REPLACE INTO stops(scope,reason,ts) VALUES (?,?,?)")
    assert s.endswith("ON CONFLICT (scope) DO UPDATE SET reason=EXCLUDED.reason, ts=EXCLUDED.ts")
    assert translate("INSERT INTO worker_runs (task) VALUES (?)").endswith("RETURNING id")
    assert "DOUBLE PRECISION" in translate("lease_expires REAL NOT NULL")
    assert "BIGSERIAL PRIMARY KEY" in translate("id INTEGER PRIMARY KEY AUTOINCREMENT")


def test_rows_read_by_name_and_position_like_sqlite():
    r = edb.Row(["task", "sid"], ("T", "s1"))
    assert r[0] == "T" and r["sid"] == "s1" and dict(r) == {"task": "T", "sid": "s1"}
    with pytest.raises(IndexError):
        r["nope"]


def test_without_a_database_url_the_queue_is_todays_sqlite_queue():
    store = Store(":memory:")
    q = open_queue(store, weekly_cap_usd=100.0, env={})
    assert type(q) is ElasticQueue and q.store is store


def test_a_database_url_must_be_postgres():
    with pytest.raises(ValueError):
        open_queue(Store(":memory:"), weekly_cap_usd=100.0,
                   env={edb.DB_URL_ENV: "mysql://x"})


def test_the_ledger_needs_a_positive_ceiling():
    with pytest.raises(ValueError):
        WeeklyLedger(Store(":memory:"), 0)


def test_weeks_start_on_monday_utc_like_the_openrouter_key():
    assert week_of(1_800_000_000.0) == "2027-01-11"          # Friday 15 Jan 2027
    assert week_of(1_800_000_000.0 + 3 * 86400) == "2027-01-18"


# -- the contract, on both backends -------------------------------------------
def test_one_lease_per_subtask_with_fencing(backend):
    q = backend.queue()
    q.enqueue(plan_for(1))
    assert q.enqueue(plan_for(1)) == 0                 # idempotent
    a = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert a and a.role == BUILD and a.fence == 1
    assert q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1) is None


def test_four_roles_by_four_vendors_and_no_vendor_checks_twice(backend):
    q = backend.queue()
    q.enqueue(plan_for(1))
    b = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=SHA)
    assert q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1) is None   # builder never checks
    for role, vendor in ((REVIEW, "v2"), (REDTEAM, "v3")):
        c = q.claim("a-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1)
        assert c.role == role
        q.complete(c, PASS, spent_usd=0.01, head_sha=SHA)
        assert q.claim("a-" + vendor, vendor, vendor + "/m", task="T", reserve_usd=0.1) is None
    c = q.claim("a4", "v4", "v4/m", task="T", reserve_usd=0.1)
    assert c.role == VERIFY
    assert q.complete(c, PASS, spent_usd=0.01, head_sha=SHA) == DONE


def test_an_expired_lease_is_taken_over_and_its_late_result_refused(backend):
    q = backend.queue(ttl=30)
    q.enqueue(plan_for(1))
    lost = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    backend.clock.advance(31)
    new = q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1)
    assert new and new.fence == lost.fence + 1
    with pytest.raises(StaleLease):
        q.complete(lost, PASS, spent_usd=0.01)
    with pytest.raises(StaleLease):
        q.heartbeat(lost)
    row = q.subtasks("T")[0]
    assert row["unknown_calls"] == 1 and row["unknown_usd"] == pytest.approx(0.1)


def test_the_same_result_twice_is_recorded_once(backend):
    q = backend.queue()
    q.enqueue(plan_for(1))
    c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    assert q.complete(c, PASS, spent_usd=0.02, branch="b", head_sha=SHA) == REVIEW
    assert q.complete(c, PASS, spent_usd=0.02, branch="b", head_sha=SHA) == REVIEW
    assert q.subtasks("T")[0]["spent_usd"] == pytest.approx(0.02)


def test_a_rejection_sends_it_back_to_build(backend):
    q = backend.queue()
    q.enqueue(plan_for(1))
    b = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.complete(b, PASS, spent_usd=0.01, branch="b", head_sha=SHA)
    r = q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1)
    assert q.complete(r, REJECT, spent_usd=0.01) == BUILD


def test_cancel_and_stop_switches_refuse_new_claims(backend):
    q = backend.queue()
    q.enqueue(plan_for(2))
    c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.1)
    q.cancel("T", "enough")
    assert q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.1) is None
    assert q.complete(c, PASS, spent_usd=0.03) == CANCELLED
    assert {r["stage"] for r in q.subtasks("T")} == {CANCELLED}
    q2 = backend.queue()                       # another machine sees the same stop
    assert q2.store.stopped("task:T")
    q2.enqueue(plan_for(1, task="U"))
    q2.store.stop("elastic", "maintenance")
    assert q.claim("a3", "v3", "v3/m", task="U", reserve_usd=0.1) is None


def test_a_subtask_budget_is_never_exceeded(backend):
    q = backend.queue()
    q.enqueue(plan_for(1, budget=1))        # 0.75 for the one sub-task
    for _ in range(6):
        c = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.25)
        if c is None:
            break
        q.complete(c, "error", spent_usd=None)     # unknown: worst case 0.25 each
    row = q.subtasks("T")[0]
    assert row["spent_usd"] + row["unknown_usd"] <= row["budget_usd"] + 1e-9


def test_agents_show_in_worker_runs_on_every_backend(backend):
    q = backend.queue()
    q.enqueue(plan_for(1))
    c = q.claim("a1", "openai", "openai/gpt", task="T", reserve_usd=0.1)
    q.heartbeat(c)
    q.complete(c, PASS, spent_usd=None, branch="b", head_sha=SHA)
    with q.store._lock:
        runs = [dict(r) for r in q.store.db.execute("SELECT * FROM worker_runs")]
    assert len(runs) == 1 and runs[0]["task"] == "T#s1" and runs[0]["outcome"] == PASS
    assert runs[0]["finished_at"] is not None


def _fake_agent(claim, beat):
    beat()
    return {"outcome": PASS, "spent_usd": 0.01, "branch": f"b/{claim.sid}",
            "head_sha": SHA}


def test_thirty_machines_drain_one_queue_without_a_double_lease(backend):
    """Thirty workers, each with its own connection (on Postgres, its own
    session, as a separate machine would have), drain 20 sub-tasks."""
    seed = backend.queue()
    seed.enqueue(plan_for(20, budget=40))
    errors, stats = [], []
    vendors = ("v1", "v2", "v3", "v4", "v5")

    def run(i):
        try:
            q = backend.queue()
            stats.append(worker_loop(q, offline=True, agent_fn=_fake_agent, agent=f"w{i}", vendor=vendors[i % 5],
                                     model=vendors[i % 5] + "/m", task="T", reserve_usd=0.1, idle_exit=True))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(repr(exc))

    for _round in range(6):
        threads = [threading.Thread(target=run, args=(i,)) for i in range(30)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if seed.finished("T"):
            break
    assert not errors
    rows = seed.subtasks("T")
    assert {r["stage"] for r in rows} == {DONE}
    with seed.store._lock:
        agents = [dict(r) for r in seed.store.db.execute(
            "SELECT task, sid, fence, role, vendor FROM elastic_agents")]
        touches = [dict(r) for r in seed.store.db.execute(
            "SELECT sid, role, vendor FROM elastic_touches")]
    keys = [(a["task"], a["sid"], a["fence"]) for a in agents]
    assert len(keys) == len(set(keys))          # one agent per lease, never two
    for r in rows:
        mine = [t for t in touches if t["sid"] == r["sid"]]
        builders = {t["vendor"] for t in mine if t["role"] == BUILD}
        checkers = [t["vendor"] for t in mine if t["role"] in CHECK_ROLES]
        assert not builders & set(checkers) and len(checkers) == len(set(checkers)) == 3


# -- the shared weekly ledger ---------------------------------------------------
def test_many_machines_never_commit_more_than_the_weekly_ceiling(backend):
    seed = backend.queue(cap=1.0)
    seed.enqueue(plan_for(30, budget=100))
    claims, lock = [], threading.Lock()

    def grab(i):
        q = backend.queue(cap=1.0)
        c = q.claim(f"w{i}", f"v{i}", f"v{i}/m", task="T", reserve_usd=0.25)
        if c:
            with lock:
                claims.append(c)

    threads = [threading.Thread(target=grab, args=(i,)) for i in range(30)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(claims) == 4                     # 4 x 0.25 = the whole ceiling
    tot = seed.ledger.totals()
    assert tot["reserved_usd"] == pytest.approx(1.0)
    assert seed.claim("late", "vz", "vz/m", task="T", reserve_usd=0.25) is None


def test_a_known_charge_frees_the_rest_and_an_unknown_one_keeps_it(backend):
    q = backend.queue(cap=0.5)
    q.enqueue(plan_for(3, budget=20))
    a = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.25)
    b = q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.25)
    assert q.claim("c", "v3", "v3/m", task="T", reserve_usd=0.25) is None
    q.complete(a, PASS, spent_usd=0.05)
    q.complete(a, PASS, spent_usd=0.05)         # settled once
    q.complete(b, "error", spent_usd=None)
    tot = q.ledger.totals()
    assert tot["spent_usd"] == pytest.approx(0.05) and tot["unknown_usd"] == pytest.approx(0.25)
    assert tot["reserved_usd"] == pytest.approx(0.0)
    # 0.5 - 0.05 known - 0.25 unknown leaves 0.2
    assert q.claim("c", "v3", "v3/m", task="T", reserve_usd=0.25) is None
    assert q.claim("c", "v3", "v3/m", task="T", reserve_usd=0.2) is not None


def test_a_lost_agents_allowance_stays_counted(backend):
    q = backend.queue(ttl=30, cap=0.5)
    q.enqueue(plan_for(1, budget=20))
    q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.25)
    backend.clock.advance(31)
    assert q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.25) is not None
    assert q.claim("c", "v3", "v3/m", task="T", reserve_usd=0.25) is None     # 0.5 held
    assert q.ledger.totals()["reserved_usd"] == pytest.approx(0.5)


def test_no_work_gives_the_reservation_back(backend):
    q = backend.queue(cap=0.5)
    assert q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.25) is None
    assert q.ledger.totals()["reserved_usd"] == pytest.approx(0.0)


def test_a_new_week_starts_clean_and_a_lower_ceiling_applies_at_once(backend):
    q = backend.queue(cap=0.5)
    q.enqueue(plan_for(4, budget=40))
    q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.25)
    q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.25)
    assert q.claim("c", "v3", "v3/m", task="T", reserve_usd=0.25) is None
    backend.clock.advance(7 * 86400)
    low = backend.queue(cap=0.25)                    # someone lowered the ceiling
    assert low.claim("c", "v3", "v3/m", task="T", reserve_usd=0.25) is not None
    high = backend.queue(cap=10.0)                   # raising it mid-week does not loosen it
    assert high.claim("d", "v4", "v4/m", task="T", reserve_usd=0.25) is None


def test_an_abandoned_lease_settles_its_weekly_reservation(backend):
    """#250 R1-F7 added abandon(): on the shared ledger a known spend frees
    the rest of the allowance; an unknown one keeps it all counted."""
    q = backend.queue(cap=10.0)
    q.enqueue(plan_for(2))
    a = q.claim("a1", "v1", "v1/m", task="T", reserve_usd=0.5)
    b = q.claim("a2", "v2", "v2/m", task="T", reserve_usd=0.5)
    q.abandon(a, spent_usd=0.1)
    q.abandon(b, spent_usd=None)
    t = q.ledger.totals()
    assert t["spent_usd"] == pytest.approx(0.1)
    assert t["unknown_usd"] == pytest.approx(0.5) and t["reserved_usd"] == pytest.approx(0.0)


# -- independent review of e7f23a0 on #252 ------------------------------------
MONDAY = 1_800_000_000.0 + 3 * 86400 - (1_800_000_000.0 % 86400)      # 18 Jan 2027, 00:00 UTC


def _ledger_rows(q):
    with q.store._lock:
        return [dict(r) for r in q.store.db.execute("SELECT * FROM elastic_reservations ORDER BY created_at, id")]


@pytest.mark.parametrize("usd", [-0.5, 0, float("nan"), float("inf"), True])
def test_a_reservation_must_be_finite_and_positive(backend, usd):
    q = backend.queue(cap=0.5)
    q.enqueue(plan_for(2, budget=20))
    with pytest.raises(ValueError):
        q.ledger.reserve("direct", usd)
    with pytest.raises(ValueError):
        q.claim("a", "v1", "v1/m", task="T", reserve_usd=usd)
    assert _ledger_rows(q) == [] and q.ledger.totals()["reserved_usd"] == 0
    assert q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.75) is None      # no capacity was made


def test_the_database_itself_refuses_a_negative_reservation(backend):
    q = backend.queue(cap=0.5)
    for sql, args in (("INSERT INTO elastic_reservations(id,week,usd,state,created_at) VALUES (?,?,?,?,?)",
                       ("x", "2027-01-11", -0.5, "open", 1.0)),
                      ("INSERT INTO elastic_week(week,cap_usd,reserved_usd) VALUES (?,?,?)",
                       ("2027-01-11", 0.5, -0.5))):
        with pytest.raises(Exception, match="(?i)check"):
            q.store._tx(lambda db: db.execute(sql, args))
    assert _ledger_rows(q) == []


def test_a_lease_that_runs_into_a_new_week_is_held_there_before_its_next_call(backend):
    q = backend.queue(ttl=3600, cap=0.5)
    q.enqueue(plan_for(2, budget=20))
    backend.clock.t = MONDAY - 60
    c = q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.5)
    old = q.ledger.totals()["week"]
    assert q.heartbeat(c) and len(_ledger_rows(q)) == 1                 # same week: nothing moves
    backend.clock.t = MONDAY + 60
    c = q.heartbeat(c)                                                  # before the next paid call
    new = q.ledger.totals()
    assert new["week"] != old and new["reserved_usd"] == pytest.approx(0.5)
    assert q.claim("b", "v2", "v2/m", task="T", reserve_usd=0.5) is None    # the new week is full
    before = q.ledger.totals(MONDAY - 60)
    assert before["reserved_usd"] == pytest.approx(0) and before["unknown_usd"] == pytest.approx(0.5)
    q.heartbeat(c)
    assert len(_ledger_rows(q)) == 2                                    # carried once
    q.complete(c, PASS, spent_usd=0.1, branch="b", head_sha=SHA)
    new = q.ledger.totals()
    assert new["spent_usd"] == pytest.approx(0.1) and new["reserved_usd"] == pytest.approx(0)


def test_a_lease_that_does_not_fit_the_new_week_stops_before_spending(backend):
    q = backend.queue(ttl=3600, cap=0.5)
    q.enqueue(plan_for(3, budget=20))
    backend.clock.t = MONDAY - 60
    paid = []

    def agent(claim, beat):
        beat()
        paid.append("before midnight")
        backend.clock.t = MONDAY + 60
        assert backend.queue(ttl=3600, cap=0.5).claim("b", "v2", "v2/m", task="T", reserve_usd=0.5)
        beat()
        paid.append("after midnight")
        return {"outcome": PASS, "spent_usd": 0.2, "branch": "b", "head_sha": SHA}
    stats = worker_loop(q, offline=True, agent_fn=agent, agent="a", vendor="v1", model="v1/m", task="T", reserve_usd=0.5,
                        max_claims=1)
    assert paid == ["before midnight"] and stats["cancelled"] == 1
    assert q.ledger.totals()["reserved_usd"] == pytest.approx(0.5)      # only the other machine's
    assert q.ledger.totals(MONDAY - 60)["unknown_usd"] == pytest.approx(0.5)


def test_the_pool_worker_keeps_using_the_shared_queue(monkeypatch):
    """The worker learns its models after it has opened the queue: it must say
    so to that queue, never open a second, local one."""
    import types
    from runtime import elastic_cli as cli
    from runtime.budget import Budget, BudgetPolicy
    store = Store(":memory:")
    shared = LedgeredQueue(store, WeeklyLedger(store, 5.0))
    shared.enqueue(plan_for(1, task="issue#7"))
    budget = Budget(Store(":memory:"), BudgetPolicy(weekly_usd=5.0), enabled=True, env={})
    closed = []
    store.close = lambda: closed.append(True)
    team = [(v, v + "/m") for v in ("v1", "v2", "v3", "v4")]
    used = []
    monkeypatch.setenv("LEDGERSLAB_WORKER_POOL", "render")
    monkeypatch.setattr(cli, "setup", lambda env: types.SimpleNamespace(
        policy=types.SimpleNamespace(weekly_cap=5.0)))
    monkeypatch.setattr(cli, "_pool_issue", lambda ctx, queue, task: ({"number": 7}, None))
    monkeypatch.setattr(cli, "_providers", lambda *a, **k: (None, team, 5.0, None, budget))
    monkeypatch.setattr(cli, "open_queue", lambda *a, **k: shared)
    monkeypatch.setattr(cli, "_weekly_gate", lambda *a, **k: (lambda claim: True))   # #250 R2-F1
    monkeypatch.setattr(cli, "_agent_fn", lambda ctx, queue, *a, **k: used.append(queue) or (
        lambda c, beat: {"outcome": PASS, "spent_usd": 0.01, "branch": "b", "head_sha": SHA}))
    monkeypatch.setattr(cli.signal, "signal", lambda *a: None)
    env = {"LEDGERSLAB_WORKER_POOL": "render", "LEDGERSLAB_WORKER_POOL_MAX": "4"}
    assert cli.worker(types.SimpleNamespace(state=":memory:", agent="w", vendor="v1", task=None,
                                            once=True, poll=0), env) == 0
    assert used == [shared] and shared.models == {m for _, m in team}
    assert closed == [True]                                   # #252 N2: the shared connection is closed
    assert shared.ledger.totals()["spent_usd"] == pytest.approx(0.01)


def test_250_r2f5_a_refused_start_gives_the_weekly_reservation_back(backend):
    q = backend.queue(cap=1.0)
    q.enqueue(plan_for(1))
    worker_loop(q, lambda c, beat: {"outcome": PASS}, offline=True, agent="a", vendor="v1", model="v1/m",
                task="T", reserve_usd=0.5, reserve=lambda c: False)
    t = q.ledger.totals()
    assert t["reserved_usd"] == pytest.approx(0) and t["unknown_usd"] == pytest.approx(0)
    assert q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.5) is not None   # v1 still eligible


def test_250_r2f3_cancel_settles_the_weekly_reservation_of_a_silent_worker(backend):
    q = backend.queue(cap=1.0)
    q.enqueue(plan_for(1))
    q.claim("a", "v1", "v1/m", task="T", reserve_usd=0.5)
    q.cancel("T", "stop")
    t = q.ledger.totals()
    assert t["reserved_usd"] == pytest.approx(0) and t["unknown_usd"] == pytest.approx(0.5)


# -- #252 Grok review of 25424db: F2 and F3, one transaction each --------------
def test_252_f2_a_cancel_from_another_machine_never_falls_inside_a_claim(backend):
    a, b = backend.queue(cap=1.0), backend.queue(cap=1.0)
    a.enqueue(plan_for(1))
    attach, other = a.ledger.attach, []

    def attach_then_race(rid, claim):
        t = threading.Thread(target=lambda: b.cancel("T", "stop"))
        t.start()
        t.join(0.5)                          # with the fix B waits for A's transaction
        other.append(t)
        attach(rid, claim)
    a.ledger.attach = attach_then_race
    claim = a.claim("a", "v1", "v1/m", task="T", reserve_usd=0.5)
    other[0].join(10)
    assert claim is not None
    t = a.ledger.totals()
    assert t["reserved_usd"] == pytest.approx(0)          # nothing left open
    assert t["unknown_usd"] == pytest.approx(0.5)         # cancelled at its worst case


def test_252_f3_a_claim_from_another_machine_never_falls_inside_a_cancel(backend):
    a, b = backend.queue(cap=1.0), backend.queue(cap=1.0)
    a.enqueue(plan_for(1))
    stop, other, got = a.store.stop, [], []

    def race_then_stop(*args, **kw):
        t = threading.Thread(target=lambda: got.append(b.claim("b", "v1", "v1/m", task="T", reserve_usd=0.5)))
        t.start()
        t.join(0.5)
        other.append(t)
        return stop(*args, **kw)
    a.store.stop = race_then_stop
    a.cancel("T", "stop")
    other[0].join(10)
    t = a.ledger.totals()
    assert t["reserved_usd"] == pytest.approx(0)          # no reservation stuck open
    if got and got[0] is not None:                        # a claim that won is cancelled and settled
        assert t["unknown_usd"] == pytest.approx(0.5)


def test_252_n1_the_database_url_is_never_kept():
    store = PgStore.__new__(PgStore)
    assert "self.url" not in open(edb.__file__).read()
    assert not hasattr(store, "url")


def test_nested_transactions_commit_or_roll_back_together(tmp_path):
    s = Store(str(tmp_path / "s.db"))
    with pytest.raises(RuntimeError):
        s._tx(lambda db: (s._tx(lambda d: s._audit(d, "k", "a", "x")), (_ for _ in ()).throw(RuntimeError())))
    assert s.db.execute("SELECT count(*) FROM audit WHERE action='x'").fetchone()[0] == 0
    s._tx(lambda db: s._tx(lambda d: s._audit(d, "k", "a", "y")))
    assert s.db.execute("SELECT count(*) FROM audit WHERE action='y'").fetchone()[0] == 1


# -- stopping workers: a shutdown is one process, a stop switch is shared (#252) --
def _command(backend, monkeypatch, *argv):
    """``python -m runtime elastic ...`` against this backend's database."""
    from runtime.__main__ import main
    if backend.kind == "postgres":
        monkeypatch.setenv(edb.DB_URL_ENV, PG_URL)
    else:
        monkeypatch.delenv(edb.DB_URL_ENV, raising=False)
    monkeypatch.delenv("LEDGERSLAB_ELASTIC", raising=False)     # works while elastic runs are off
    return main(["--state", backend.path, "elastic", *argv])


@pytest.mark.parametrize("scope", ["elastic", "peer:w", "vendor:v1"])
def test_252_the_stop_commands_reach_the_queue_the_workers_use(backend, monkeypatch, scope):
    q = backend.queue(cap=1.0)
    q.enqueue(plan_for(1))
    assert _command(backend, monkeypatch, "stop", "--scope", scope, "--reason", "test") == 0
    assert q.store.stopped(scope) and q.claim("w", "v1", "v1/m", task="T", reserve_usd=0.1) is None
    assert _command(backend, monkeypatch, "resume", "--scope", scope) == 0
    assert not q.store.stopped(scope) and q.claim("w", "v1", "v1/m", task="T", reserve_usd=0.1) is not None


def test_252_a_misspelt_scope_is_refused_not_ignored(backend, monkeypatch, capsys):
    assert _command(backend, monkeypatch, "stop", "--scope", "worker-3") == 2
    assert "scope" in capsys.readouterr().out


@pytest.mark.parametrize("fails", [False, True])
def test_252_a_shutdown_inside_a_transaction_neither_hangs_nor_is_lost(backend, fails):
    """SIGTERM lands while the worker is writing, and that write may roll back."""
    import os
    import signal
    from runtime.elastic_cli import Shutdown
    q = backend.queue(cap=1.0)
    q.enqueue(plan_for(2))
    before = signal.getsignal(signal.SIGTERM)
    try:
        halted, calls = Shutdown(), []

        def write(db):
            db.execute("SELECT 1 FROM stops").fetchone()
            os.kill(os.getpid(), signal.SIGTERM)
            db.execute("SELECT 1 FROM stops").fetchone()
            if fails:
                raise RuntimeError("the step failed")
        try:
            q.store._tx(write)
        except RuntimeError:
            assert fails
        stats = worker_loop(q, lambda c, beat: calls.append(c), offline=True, agent="w", vendor="v1", model="v1/m",
                            task="T", reserve_usd=0.1, halted=halted)
    finally:
        signal.signal(signal.SIGTERM, before)
    assert halted() and stats["claims"] == 0 and calls == []
    assert q.claim("w", "v1", "v1/m", task="T", reserve_usd=0.1) is not None      # started again, it works
