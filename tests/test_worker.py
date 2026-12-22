"""The durable worker: supervision loop, provenance gate and stand-down."""
import json
import subprocess
from pathlib import Path

import pytest

from runtime import autonomous
from runtime.__main__ import main
from runtime.worker import (Worker, WorkerConfig, WorkerRefused, task_command,
                            verify_worker_context)

HEAD = "a" * 40


class Proc:
    def __init__(self):
        self.code = None
        self.signals = []

    def poll(self):
        return self.code

    def terminate(self):
        self.signals.append("TERM")

    def kill(self):
        self.signals.append("KILL")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(tmp_path, tasks=(7, 8, 9), teams=2, head=HEAD, **cfg):
    clock = Clock()
    procs = {}
    calls = {"discover": 0, "head": 0}
    found = {"tasks": list(tasks), "teams": teams}

    def discover():
        calls["discover"] += 1
        if isinstance(found.get("error"), Exception):
            raise found["error"]
        return dict(found)

    def current_head():
        calls["head"] += 1
        return found.get("head", head)

    def launch(issue, path):
        procs[issue] = Proc()
        path.write_text('progress line\n{"issue": %d, "merged_to_staging": true}\n' % issue)
        return procs[issue]

    w = Worker(WorkerConfig(tmp_path, **cfg), HEAD, discover, current_head, launch,
               clock=clock, wall=lambda: 1_766_000_000)
    return w, clock, procs, calls, found


def test_launches_up_to_the_teams_and_never_twice(tmp_path):
    w, _, procs, _, _ = make(tmp_path)
    out = w.tick()
    assert out["launched"] == [7, 8] and out["state"] == "working"
    assert w.tick()["launched"] == []           # 7 and 8 still running; ceiling reached
    procs[7].code = 0
    out = w.tick()
    assert [f["issue"] for f in out["finished"]] == [7]
    assert out["finished"][0]["report"] == {"issue": 7, "merged_to_staging": True}
    assert out["launched"] == [7] or out["launched"] == [9]
    assert sorted(w.running) == sorted({8, *out["launched"]})


def test_heartbeat_is_written(tmp_path):
    w, _, _, _, _ = make(tmp_path)
    w.tick()
    beat = json.loads((tmp_path / "heartbeat.json").read_text())
    assert beat["running"] == [7, 8] and beat["commit"] == HEAD[:12] and beat["state"] == "working"


def test_light_ticks_do_not_call_github(tmp_path):
    w, _, procs, calls, _ = make(tmp_path)
    w.tick()
    calls.update(discover=0, head=0)
    procs[8].code = 1
    out = w.tick(full=False)
    assert [f["issue"] for f in out["finished"]] == [8] and out["launched"] == []
    assert calls == {"discover": 0, "head": 0}


def test_a_task_over_its_time_limit_is_stopped_then_killed(tmp_path):
    w, clock, procs, _, _ = make(tmp_path, teams=1, task_timeout=600, grace=30)
    w.tick()
    clock.t += 601
    assert w.tick(full=False)["killed"] == [7] and procs[7].signals == ["TERM"]
    clock.t += 31
    w.tick(full=False)
    assert procs[7].signals == ["TERM", "KILL"]
    procs[7].code = -9
    assert [f["issue"] for f in w.tick(full=False)["finished"]] == [7]


def test_when_main_moves_nothing_new_is_launched(tmp_path):
    w, _, procs, calls, found = make(tmp_path, teams=1)
    w.tick()
    found["head"] = "b" * 40
    procs[7].code = 0
    out = w.tick()
    assert out["launched"] == [] and w.stale and "main moved" in out["state"]
    assert w.idle
    found["head"] = HEAD       # even if main moves back, a stale worker stays stale
    assert w.tick()["launched"] == []


def test_github_unreachable_launches_nothing(tmp_path):
    w, _, _, _, found = make(tmp_path)
    found["error"] = OSError("down")
    out = w.tick()
    assert out["launched"] == [] and out["state"] == "discovery failed"

    w2, _, _, _, _ = make(tmp_path)
    w2.head = lambda: (_ for _ in ()).throw(OSError("down"))
    assert w2.tick()["state"] == "unverified" and w2.idle


@pytest.mark.parametrize("found, state", [({"stopped": True}, "stopped"),
                                          ({"on": False}, "switched off")])
def test_stop_and_switch_off_launch_nothing(tmp_path, found, state):
    w, _, _, _, f = make(tmp_path)
    f.update(found)
    out = w.tick()
    assert out["launched"] == [] and out["state"] == state


def test_drain_lets_running_tasks_finish_first_and_launches_none(tmp_path, monkeypatch):
    swept = []
    monkeypatch.setattr("runtime.worker.sweep_containers", swept.append)
    w, clock, procs, _, _ = make(tmp_path, grace=30, drain=600)
    w.tick()
    w.drain()
    assert w.tick()["state"] == "draining" and w.tick()["launched"] == []
    assert procs[7].signals == [] and procs[8].signals == []   # still finishing
    procs[8].code = 0                                          # one finishes in time
    clock.t += 601
    w.tick(full=False)
    assert procs[7].signals == ["TERM"]
    clock.t += 31
    w.tick(full=False)
    assert procs[7].signals == ["TERM", "KILL"] and swept == [7]   # its container removed


def test_config_limits_and_task_command(tmp_path):
    with pytest.raises(ValueError):
        WorkerConfig(tmp_path, poll=5)
    with pytest.raises(ValueError):
        WorkerConfig(tmp_path, max_steps=41)
    cmd = task_command(WorkerConfig(tmp_path), 12)
    assert cmd[1:] == ["-m", "runtime", "--state", str(tmp_path / "issue-12.db"), "run",
                       "--issue", "12", "--max-steps", "40", "--ci-timeout", "900"]


# -- provenance ---------------------------------------------------------------

def _repo(tmp_path):
    root = tmp_path / "code"
    root.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"],
                 ["config", "user.name", "t"]):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "c"], cwd=root, check=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True,
                         capture_output=True, text=True).stdout.strip()
    return root, sha


class GH:
    base = "/repos/o/r"

    def __init__(self, sha):
        self.sha = sha

    executor = "worker"

    def get(self, path):
        if path == "/repos/o/r/actions/variables/LEDGERSLAB_EXECUTOR":
            if self.executor is None:
                raise OSError("GitHub GET returned HTTP 403")
            return {"name": "LEDGERSLAB_EXECUTOR", "value": self.executor}
        assert path == "/repos/o/r/branches/main"
        return {"commit": {"sha": self.sha}}


ENV = {"LEDGERSLAB_EXECUTOR": "worker"}
IMAGE = "sha256:" + "f" * 64


def test_worker_context_accepts_a_clean_checkout_of_mains_head(tmp_path):
    root, sha = _repo(tmp_path)
    assert verify_worker_context(ENV, GH(sha), IMAGE, cwd=root, docker=lambda _: True) == sha


@pytest.mark.parametrize("env, image, docker, why", [
    ({}, IMAGE, True, "LEDGERSLAB_EXECUTOR"),
    ({**ENV, "GITHUB_ACTIONS": "true"}, IMAGE, True, "GitHub Actions"),
    (ENV, None, True, "TEST_IMAGE"),
    (ENV, IMAGE, False, "not available to Docker"),
])
def test_worker_context_refusals(tmp_path, env, image, docker, why):
    root, sha = _repo(tmp_path)
    with pytest.raises(WorkerRefused, match=why):
        verify_worker_context(env, GH(sha), image, cwd=root, docker=lambda _: docker)


def test_worker_context_refuses_local_changes_or_another_commit(tmp_path):
    root, sha = _repo(tmp_path)
    with pytest.raises(WorkerRefused, match="not running main's current head"):
        verify_worker_context(ENV, GH("b" * 40), IMAGE, cwd=root, docker=lambda _: True)
    (root / "extra.py").write_text("import os\n")              # untracked: refused too
    with pytest.raises(WorkerRefused, match="local changes"):
        verify_worker_context(ENV, GH(sha), IMAGE, cwd=root, docker=lambda _: True)
    (root / "extra.py").unlink()
    (root / "a.py").write_text("x = 2\n")
    with pytest.raises(WorkerRefused, match="local changes"):
        verify_worker_context(ENV, GH(sha), IMAGE, cwd=root, docker=lambda _: True)
    with pytest.raises(WorkerRefused, match="git checkout"):
        verify_worker_context(ENV, GH(sha), IMAGE, cwd=tmp_path, docker=lambda _: True)


# -- the workflow stands down -------------------------------------------------

def test_workflow_discovery_stands_down_for_the_worker(monkeypatch, capsys):
    def never(*_a, **_k):
        raise AssertionError("the workflow must not discover work while the worker runs")
    monkeypatch.setattr(autonomous, "discover", never)
    monkeypatch.setenv("LEDGERSLAB", json.dumps({"on": True, "trusted_ids": [1]}))
    monkeypatch.setenv("LEDGERSLAB_EXECUTOR", "worker")
    assert main(["--state", ":memory:", "run", "--discover"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["executor"] == "worker" and out["tasks"] == []
    text = Path(".github/workflows/ledgerslab.yml").read_text()
    assert "LEDGERSLAB_EXECUTOR: ${{ vars.LEDGERSLAB_EXECUTOR }}" in text


def test_paid_run_outside_actions_still_needs_the_worker_switch(monkeypatch, capsys):
    """Without LEDGERSLAB_EXECUTOR=worker the approved-workflow check applies."""
    from runtime import pilot_gates
    seen = []
    monkeypatch.setattr(pilot_gates, "verify_workflow_context",
                        lambda *a, **k: seen.append(a) or (_ for _ in ()).throw(
                            pilot_gates.AppAuthError("workflow required")))
    monkeypatch.setenv("LEDGERSLAB", json.dumps({"on": True, "trusted_ids": [1]}))
    monkeypatch.setenv("LEDGERSLAB_PAID_CALLS", "enabled")
    monkeypatch.delenv("LEDGERSLAB_EXECUTOR", raising=False)
    monkeypatch.setenv("LEDGERSLAB_TEST_IMAGE", IMAGE)
    monkeypatch.setenv("LEDGERSLAB_REPOSITORY", "AJ78607860/ledgerslab")
    monkeypatch.setenv("LEDGERSLAB_PILOT_BUDGET", json.dumps({"weekly_usd": 5}))
    main(["--state", ":memory:", "run", "--issue", "7"])
    assert seen, "the workflow check must run when the worker switch is off"
    assert "workflow required" in capsys.readouterr().out


def test_a_worker_task_stops_before_any_paid_call_when_provenance_fails(monkeypatch, capsys):
    import runtime.__main__ as cli
    from runtime import github_app, pilot_gates, worker

    class App:
        def __init__(self, *_):
            pass

        def app(self):
            return {"slug": "ledgerslab"}

    class Writer:
        repo, base = "AJ78607860/ledgerslab", "/repos/AJ78607860/ledgerslab"

        def secret_values(self):
            return []

    reached = []
    monkeypatch.setattr(cli, "GitHubApp", App)
    monkeypatch.setattr(github_app, "select_installation", lambda *_: {})
    monkeypatch.setattr(github_app, "write_client", lambda *_: Writer())
    monkeypatch.setattr(pilot_gates, "verify_pilot_installation", lambda *_: None)
    monkeypatch.setattr(pilot_gates, "verify_workflow_context",
                        lambda *_a, **_k: reached.append("workflow"))
    monkeypatch.setattr(pilot_gates, "verify_github_gates",
                        lambda *_a, **_k: reached.append("past the worker gate"))

    def refuse(*_a, **_k):
        raise worker.WorkerRefused("the worker is not running main's current head")
    monkeypatch.setattr(worker, "verify_worker_context", refuse)
    for key, value in {"LEDGERSLAB": json.dumps({"on": True, "trusted_ids": [1]}),
                       "LEDGERSLAB_PAID_CALLS": "enabled", "LEDGERSLAB_EXECUTOR": "worker",
                       "LEDGERSLAB_TEST_IMAGE": IMAGE,
                       "LEDGERSLAB_REPOSITORY": "AJ78607860/ledgerslab",
                       "LEDGERSLAB_PILOT_BUDGET": json.dumps({"weekly_usd": 5}),
                       "LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS": "1",
                       "LEDGERSLAB_PILOT_HANDOVER_KEY": "k" * 32,
                       "LEDGERSLAB_PILOT_INSTALLATION_ID": "1"}.items():
        monkeypatch.setenv(key, value)
    main(["--state", ":memory:", "run", "--issue", "7"])
    assert reached == [], reached       # neither the workflow check nor anything after
    assert "not running main's current head" in capsys.readouterr().out


def test_one_executor_the_repository_variable_must_say_worker(tmp_path):
    root, sha = _repo(tmp_path)
    for value, why in ((None, "can't confirm"), ("", "is not 'worker'"),
                       ("workflow", "is not 'worker'")):
        gh = GH(sha)
        gh.executor = value
        with pytest.raises(WorkerRefused, match=why):
            verify_worker_context(ENV, gh, IMAGE, cwd=root, docker=lambda _: True)


def test_one_worker_per_state_directory(tmp_path):
    from runtime.worker import host_lock
    first = host_lock(tmp_path / "state")
    with pytest.raises(WorkerRefused, match="already running"):
        host_lock(tmp_path / "state")
    first.close()
    host_lock(tmp_path / "state").close()


def test_stopping_signals_the_whole_process_group():
    import os
    import signal
    import sys
    import time
    from runtime.worker import _signal
    proc = subprocess.Popen(["sh", "-c", "sleep 60 & sleep 60"], start_new_session=True)
    time.sleep(0.2)
    _signal(proc, signal.SIGTERM)
    assert proc.wait(timeout=5) != 0
    alive = True
    for _ in range(50):                   # the child sleep went with it (once reaped)
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            alive = False
            break
        except PermissionError:
            # macOS can deny the probe transiently during teardown. Still
            # require ESRCH within the original deadline to prove exit.
            if sys.platform != "darwin" or _ == 49:
                raise
        time.sleep(0.1)
    assert not alive


def test_the_isolated_test_container_carries_the_worker_label(tmp_path, monkeypatch):
    from runtime.worker import container_label
    assert container_label(7) == "ledgerslab.worker-issue=7"
    seen = []
    monkeypatch.setenv("LEDGERSLAB_CONTAINER_LABEL", container_label(7))
    monkeypatch.setattr(subprocess, "run", lambda args, **k: seen.append(args) or
                        subprocess.CompletedProcess(args, 0, "", ""))
    from runtime.workspace import Workspace
    ws = Workspace.__new__(Workspace)
    ws.root, ws.test_image, ws.mask = tmp_path, IMAGE, (lambda t: t)
    try:
        ws._run_isolated("true", {}, 10)
    except Exception:
        pass
    runs = [a for a in seen if a[:2] == ["docker", "run"]]
    assert runs and "--label" in runs[0] and "ledgerslab.worker-issue=7" in runs[0]


def test_a_task_process_does_not_need_the_variables_scope(tmp_path):
    """The task's write token has no variables scope (#138 QA): only the
    worker process reads LEDGERSLAB_EXECUTOR."""
    root, sha = _repo(tmp_path)
    gh = GH(sha)
    gh.executor = None                     # unreadable with this token
    assert verify_worker_context(ENV, gh, IMAGE, cwd=root, docker=lambda _: True,
                                 check_executor=False) == sha
    import inspect
    from runtime import __main__ as cli
    assert "check_executor=False" in inspect.getsource(cli)


def test_elastic_supervision_with_no_provider_calls(tmp_path):
    from runtime.workforce import plan

    worker, _, procs, _, found = make(tmp_path)
    for n in (1, 5, 10, 50, 100, 1, 0):
        wanted = set(range(1, n + 1))
        previous = set(worker.running)
        for issue in previous - wanted:
            procs[issue].code = 0
        found.update(tasks=sorted(wanted), teams=plan([1] * n, 100, 100)["teams"])
        result = worker.tick()
        assert result["launched"] == sorted(wanted - previous)
        assert set(worker.running) == wanted
        assert worker.tick()["launched"] == []
        assert json.loads((tmp_path / "heartbeat.json").read_text())["running"] == sorted(wanted)
