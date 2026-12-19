"""Durable worker: a long-lived executor for autonomous tasks.

GitHub Actions runs each stage as a job cut off after 55 minutes and wakes
only on events, an hourly best-effort schedule and bounded requeues. The
worker is a supervisor that runs continuously on a machine with Docker:

    LEDGERSLAB_EXECUTOR=worker python -m runtime worker

Every ``poll`` seconds it discovers eligible tasks (the same rules as the
workflow), and runs each one as its own process, the very same
``python -m runtime run --issue N`` path the workflow runs, with a time limit
of hours rather than 55 minutes. State lives where it always has: in each
task's signed journal on GitHub, so a crash, restart or redeploy loses at most
the stage in flight, which the next pass resumes (with its checkpoint, if one
was saved).

Safety is the workflow's, kept, not relaxed:

- **Only code a human merged to main spends money.** The worker checks that
  its own checkout is clean and is exactly ``main``'s current head; every task
  process checks it again before any paid call. When ``main`` moves, the
  worker launches nothing new, lets running tasks finish, then updates itself
  to the new head and restarts (or waits for its host to redeploy it).
- **Agent code never runs on the worker's machine.** The worker refuses to
  start without Docker and an immutable test image: tests run in a container
  with no network, read-only, as a non-root user, away from the keys.
- **One executor at a time.** The worker runs only when the administrator
  sets ``LEDGERSLAB_EXECUTOR=worker`` on its host, and the workflow stands
  down only when the repository variable of the same name says ``worker``.
- All the usual controls apply to every task: the on/off switch, the stop
  label and kill switch, budgets, trusted authors, three-vendor reviews and
  the human merge to main.
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

log = logging.getLogger("ledgerslab.worker")

CODE_ROOT = Path(__file__).resolve().parents[1]
MAIN = "main"


class WorkerRefused(RuntimeError):
    """The worker may not run paid work from here. Runtime text only."""


# -- provenance --------------------------------------------------------------

def _git(*args: str, cwd: Path = CODE_ROOT) -> str:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise WorkerRefused(f"git {args[0]} failed in the worker's checkout")
    return p.stdout.strip()


def local_commit(cwd: Path = CODE_ROOT) -> str:
    """The commit the worker is running, if its checkout is clean."""
    if not (cwd / ".git").exists():
        raise WorkerRefused("the worker must run from a git checkout of main")
    # Untracked files count too: an extra module beside the keys would run.
    # Ignored files (caches, the state directory if ignored) do not.
    if _git("status", "--porcelain", cwd=cwd):
        raise WorkerRefused("the worker's checkout has local changes")
    return _git("rev-parse", "HEAD", cwd=cwd)


def main_head(gh) -> str:
    sha = (gh.get(f"{gh.base}/branches/{MAIN}").get("commit") or {}).get("sha") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise WorkerRefused("could not read main's head")
    return sha


def verify_worker_context(env, gh, test_image: str | None, cwd: Path = CODE_ROOT,
                          docker: Callable[[str], bool] | None = None,
                          check_executor: bool = True) -> str:
    """The worker's equivalent of the approved-workflow check: paid work only
    from a clean checkout of main's current head, with tests isolated."""
    if env.get("LEDGERSLAB_EXECUTOR") != "worker":
        raise WorkerRefused("the worker runs only when LEDGERSLAB_EXECUTOR=worker")
    if env.get("GITHUB_ACTIONS") == "true":
        raise WorkerRefused("the worker does not run inside GitHub Actions")
    if not test_image:
        raise WorkerRefused("the worker requires LEDGERSLAB_TEST_IMAGE: agent tests "
                            "must run in an isolated container")
    if not (docker or image_present)(test_image):
        raise WorkerRefused("the isolated test image is not available to Docker")
    commit = local_commit(cwd)
    if commit != main_head(gh):
        raise WorkerRefused("the worker is not running main's current head")
    if check_executor:
        # The worker process checks it with its read client before launching
        # anything; a task process (write token, no variables scope) skips it.
        executor_variable(gh)
    return commit


def executor_variable(gh) -> None:
    """One executor: the workflow stands down only when the repository
    variable says ``worker``, so the worker refuses unless it can read that.
    Reading it needs the App's "Variables: read" permission."""
    try:
        found = gh.get(f"{gh.base}/actions/variables/LEDGERSLAB_EXECUTOR") or {}
    except Exception:
        raise WorkerRefused("can't confirm the repository variable LEDGERSLAB_EXECUTOR is "
                            "'worker' (give the App 'Variables: read', then set it), so the "
                            "workflow might run the same tasks") from None
    if str(found.get("value") or "").strip() != "worker":
        raise WorkerRefused("the repository variable LEDGERSLAB_EXECUTOR is not 'worker', so "
                            "the workflow still runs tasks: set it first")


def host_lock(state_dir: Path):
    """One worker per state directory on this host. Returns the open lock
    file (keep it open), or raises when another worker holds it."""
    import fcntl
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(state_dir / "worker.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise WorkerRefused("another worker is already running with this state directory")
    return handle


def image_present(image: str) -> bool:
    try:
        return subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                              timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _signal(proc, sig) -> None:
    """Signal a task's whole process group (it runs in its own session)."""
    pid = getattr(proc, "pid", None)
    try:
        if isinstance(pid, int) and pid > 0:
            os.killpg(os.getpgid(pid), sig)
            return
    except (ProcessLookupError, PermissionError, OSError):
        pass
    (proc.kill if sig == signal.SIGKILL else proc.terminate)()


def container_label(issue: int) -> str:
    return f"ledgerslab.worker-issue={int(issue)}"


def sweep_containers(issue: int) -> None:
    """Remove any isolated test container a killed task left running."""
    try:
        ids = subprocess.run(["docker", "ps", "-aq", "--filter", "label=" + container_label(issue)],
                             capture_output=True, text=True, timeout=30).stdout.split()
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pass


# -- the supervisor ------------------------------------------------------------

@dataclass
class Running:
    issue: int
    proc: object
    started: float
    log_path: Path
    killing_since: float | None = None


@dataclass
class WorkerConfig:
    state_dir: Path
    poll: float = 300.0            # seconds between discovery passes
    task_timeout: float = 4 * 3600  # hard limit for one task process
    grace: float = 60.0            # SIGTERM to SIGKILL
    drain: float = 900.0           # on SIGTERM: let running tasks finish this long first
    max_steps: int = 40
    ci_timeout: int = 900
    update: bool = True            # update to main's new head when idle

    def __post_init__(self):
        if not (30 <= self.poll <= 3600 and 600 <= self.task_timeout <= 24 * 3600
                and 1 <= self.max_steps <= 40 and 1 <= self.ci_timeout <= 1200
                and 5 <= self.grace <= 600 and 0 <= self.drain <= 3600):
            raise ValueError("worker limits out of range")


@dataclass
class Worker:
    """``discover()`` returns {"tasks": [...], "teams": n} or raises;
    ``head()`` returns main's head; ``launch(issue, log_path)`` starts a task
    process. All injected so the loop is testable without GitHub."""
    cfg: WorkerConfig
    commit: str
    discover: Callable[[], dict]
    head: Callable[[], str]
    launch: Callable[[int, Path], object]
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    running: dict = field(default_factory=dict)
    stopping: bool = False
    stopping_since: float | None = None
    stale: bool = False            # main moved: launch nothing new
    finished: list = field(default_factory=list)

    def tick(self, full: bool = True) -> dict:
        """One supervision pass. Returns what happened, for logs and tests.
        A light pass (``full=False``) only reaps and enforces time limits;
        a full pass also checks main and discovers new work."""
        out: dict = {"launched": [], "finished": [], "killed": []}
        self._reap(out)
        self._enforce_timeouts(out)
        if not full:
            out["state"] = "working" if self.running else "idle"
            return out
        if self.stopping:
            out["state"] = "draining"
            return self._beat(out)
        try:
            if self.head() != self.commit:
                self.stale = True
        except Exception as exc:  # GitHub unreachable: launch nothing this pass
            out["state"], out["error"] = "unverified", type(exc).__name__
            return self._beat(out)
        if self.stale:
            out["state"] = "main moved: finishing running tasks, launching none"
            return self._beat(out)
        try:
            found = self.discover()
        except Exception as exc:
            out["state"], out["error"] = "discovery failed", type(exc).__name__
            return self._beat(out)
        if found.get("stopped") or not found.get("on", True):
            out["state"] = "stopped" if found.get("stopped") else "switched off"
            return self._beat(out)
        teams = max(0, int(found.get("teams") or 0))
        for issue in found.get("tasks") or []:
            if len(self.running) >= teams:
                break
            if not isinstance(issue, int) or issue in self.running:
                continue
            path = self.cfg.state_dir / "logs" / f"issue-{issue}-{int(self.wall())}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            self.running[issue] = Running(issue, self.launch(issue, path), self.clock(), path)
            out["launched"].append(issue)
        out["state"] = "working" if self.running else "idle"
        return self._beat(out)

    def _reap(self, out: dict) -> None:
        for issue, run in list(self.running.items()):
            code = run.proc.poll()
            if code is None:
                continue
            del self.running[issue]
            entry = {"issue": issue, "code": code,
                     "seconds": round(self.clock() - run.started), "report": _last_json(run.log_path)}
            self.finished.append(entry)
            out["finished"].append(entry)

    def _enforce_timeouts(self, out: dict) -> None:
        now = self.clock()
        draining_over = (self.stopping_since is not None
                         and now - self.stopping_since > self.cfg.drain)
        for run in self.running.values():
            if run.killing_since is None and (now - run.started > self.cfg.task_timeout
                                              or draining_over):
                # The whole process group: the task and anything it started.
                # The stage in flight is resumed from the signed journal.
                _signal(run.proc, signal.SIGTERM)
                run.killing_since = now
                out["killed"].append(run.issue)
            elif run.killing_since is not None and now - run.killing_since > self.cfg.grace:
                _signal(run.proc, signal.SIGKILL)
                sweep_containers(run.issue)

    def drain(self) -> None:
        """Stop launching. Running tasks get ``cfg.drain`` seconds to finish,
        then SIGTERM, then SIGKILL after the grace."""
        if not self.stopping:
            self.stopping, self.stopping_since = True, self.clock()

    @property
    def idle(self) -> bool:
        return not self.running

    def _beat(self, out: dict) -> dict:
        out.update({"at": round(self.wall()), "commit": self.commit[:12],
                    "running": sorted(self.running)})
        try:
            beat = self.cfg.state_dir / "heartbeat.json"
            tmp = beat.with_suffix(".tmp")
            tmp.write_text(json.dumps(out, sort_keys=True))
            tmp.replace(beat)
        except OSError:
            pass
        return out


def _last_json(path: Path) -> dict | None:
    """The task's own report: the last JSON line it printed (runtime text)."""
    try:
        for line in reversed(path.read_text(errors="replace").splitlines()):
            line = line.strip()
            if line.startswith("{"):
                data = json.loads(line)
                return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None
    return None


# -- wiring ----------------------------------------------------------------------

def task_command(cfg: WorkerConfig, issue: int) -> list[str]:
    return [sys.executable, "-m", "runtime", "--state", str(cfg.state_dir / f"issue-{issue}.db"),
            "run", "--issue", str(issue), "--max-steps", str(cfg.max_steps),
            "--ci-timeout", str(cfg.ci_timeout)]


def launcher(cfg: WorkerConfig, env) -> Callable[[int, Path], object]:
    child_env = {**env, "LEDGERSLAB_EXECUTOR": "worker", "LEDGERSLAB_PAID_CALLS": "enabled"}

    def launch(issue: int, log_path: Path):
        handle = open(log_path, "w")
        os.chmod(log_path, 0o600)
        try:
            env_for = {**child_env, "LEDGERSLAB_CONTAINER_LABEL": container_label(issue)}
            return subprocess.Popen(task_command(cfg, issue), cwd=CODE_ROOT, env=env_for,
                                    stdout=handle, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        finally:
            handle.close()
    return launch


def update_to(commit: str, cwd: Path = CODE_ROOT) -> None:
    """Move the idle worker's checkout to main's new head, reinstall if the
    requirements changed, and restart this process from the new code."""
    before = _git("rev-parse", "HEAD:requirements.txt", cwd=cwd)
    _git("fetch", "-q", "--depth", "1", "origin", MAIN, cwd=cwd)
    if _git("rev-parse", "FETCH_HEAD", cwd=cwd) != commit:
        raise WorkerRefused("main moved again during the update")
    _git("checkout", "-q", "--detach", commit, cwd=cwd)
    if _git("rev-parse", "HEAD:requirements.txt", cwd=cwd) != before:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r",
                        str(cwd / "requirements.txt")], check=True, timeout=900)
    os.execv(sys.executable, [sys.executable, "-m", "runtime", *sys.argv[1:]])


def run(cfg: WorkerConfig, env=os.environ, once: bool = False, out=sys.stdout) -> int:
    """Run the worker until SIGTERM/SIGINT (or one pass with ``once``)."""
    from .autonomous import SettingsError, apply, discover, settings
    from .github_app import GitHubApp, select_installation
    from .projects import dispatch_project
    from .workforce import plan

    try:
        control = settings(env)
        project = dispatch_project("ledgerslab", env)
        app = GitHubApp(env.get("LEDGERSLAB_PILOT_APP_ID", ""),
                        env.get("LEDGERSLAB_PILOT_APP_PRIVATE_KEY", ""))
        installation = select_installation(app, env.get("LEDGERSLAB_PILOT_INSTALLATION_ID"))
    except (SettingsError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc)[:200]}), file=out)
        return 2
    apply(control)
    trusted = set(control["trusted_ids"])

    def reader():
        gh = app.readonly_token(installation, project.repository)
        gh.repo, gh.base = project.repository, gh.repo_path(project.repository)
        return gh

    try:
        lock = host_lock(cfg.state_dir)  # noqa: F841  held for the process's life
        commit = verify_worker_context(env, reader(), project.test_image)
    except WorkerRefused as exc:
        print(json.dumps({"error": str(exc)}), file=out)
        return 2

    def find() -> dict:
        current = settings(env)
        if not current["on"]:
            return {"on": False, "tasks": []}
        stop = (env.get("LEDGERSLAB_STOP") or "").strip().lower() in ("1", "true", "yes", "on")
        found = discover(reader(), trusted, stopped=stop)
        if found.get("stopped") or not found.get("tasks"):
            return {**found, "teams": 0}
        workforce = plan([found["budgets"][str(n)] for n in found["tasks"]],
                         current["weekly_usd"], current["parallel"])
        return {**found, "teams": workforce["teams"]}

    worker = Worker(cfg, commit, find, lambda: main_head(reader()), launcher(cfg, env))
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: worker.drain())
    print(json.dumps({"worker": "started", "commit": commit[:12],
                      "state_dir": str(cfg.state_dir)}), file=out, flush=True)
    next_pass = 0.0
    while True:
        full = worker.stopping or worker.clock() >= next_pass
        report = worker.tick(full=full)
        if full or report["finished"] or report["killed"]:
            print(json.dumps(report, sort_keys=True), file=out, flush=True)
        if full:
            next_pass = worker.clock() + cfg.poll
        if worker.stopping and worker.idle:
            print(json.dumps({"worker": "stopped"}), file=out, flush=True)
            return 0
        if worker.stale and worker.idle:
            if not cfg.update:
                print(json.dumps({"worker": "main moved; exiting for redeploy"}), file=out, flush=True)
                return 0
            try:
                update_to(main_head(reader()))   # does not return on success
            except (WorkerRefused, subprocess.SubprocessError, OSError) as exc:
                print(json.dumps({"worker": "update failed", "error": str(exc)[:160]}),
                      file=out, flush=True)
                return 1
        if once and worker.idle and not report["launched"]:
            return 0
        time.sleep(5)
