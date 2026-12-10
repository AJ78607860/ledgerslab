"""Build SYNTHETIC demo state for the control-centre screenshots.

Every figure comes from the real runtime code paths (Store, Budget,
LocalControlStore), driven with synthetic tasks, agents and token counts. No
provider is called and nothing here is real spend.

    python docs/evidence/control_centre_demo.py /tmp/demo
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.budget import Budget  # noqa: E402
from runtime.control import ControlBlocked, ControlGate, LocalControlStore  # noqa: E402
from runtime.store import Store  # noqa: E402
from runtime.telemetry import WORKER_RUN_ID  # noqa: E402

REPOS = {"ledgerslab": "synthetic/ledgerslab", "caliber": "synthetic/caliber"}
MODELS = {"openrouter/anthropic/claude-opus-5-5": (4.0, 20.0),
          "openrouter/openai/gpt-6.2-sol": (2.0, 10.0),
          "openrouter/google/gemini-3.6-flash": (1.35, 6.75)}


def main(out: str) -> None:
    root = Path(out)
    root.mkdir(parents=True, exist_ok=True)
    for f in root.glob("*.db*"):
        f.unlink()
    control = LocalControlStore(str(root / "control.db"))
    for model, fns in zip(MODELS, (["build", "improve"], ["build", "verify"], ["improve", "verify"])):
        control.update({"model": model, "enabled": True, "functions": fns, "confirm": "RESUME"},
                       "admin", f"approve {model}", None)
    control.update({"model": "openrouter/openai/gpt-6.2-sol",
                    "fallbacks": ["openrouter/google/gemini-3.6-flash"]}, "admin", "fallback", None)
    control.update({"budget": "overall", "windows": {"week": 250, "month": 900}}, "admin",
                   "weekly ceiling mirrors the provider key", None)
    control.update({"budget": "project:caliber", "windows": {"week": 150}}, "admin", "client cap", None)
    control.update({"budget": "function:verify", "windows": {"day": 20}}, "admin", "QA cap", None)
    control.update({"limits": {"per_task_usd": 25, "per_request_usd": 2}}, "admin", "limits", None)

    now = time.time()
    clock = [now - 40 * 3600]
    store = Store(str(root / "ledger.db"), clock=lambda: clock[0])
    prices = {tuple(m.split("/", 1)): p for m, p in MODELS.items()}
    budget = Budget(store, None, prices=prices, enabled=True, env={},
                    control=ControlGate(control, REPOS, control.record_alert))
    agents = [("agt-anthropic-01", "ready", "anthropic/claude-opus-5-5"),
              ("agt-openai-01", "review:2", "openai/gpt-6.2-sol"),
              ("agt-google-01", "review:1", "google/gemini-3.6-flash"),
              ("agt-openai-02", "ready", "openai/gpt-6.2-sol")]
    tasks = ["synthetic/ledgerslab#13", "synthetic/caliber#273", "issue#281", "synthetic/caliber#290"]
    for step in range(160):
        clock[0] = now - 40 * 3600 + step * 900
        agent, function, model = agents[step % len(agents)]
        task = tasks[(step // 3) % len(tasks)]
        run_id = store.db.execute(
            "INSERT INTO worker_runs (task,agent_id,function,provider,vendor,model,runner,started_at,"
            "heartbeat_at,finished_at,outcome) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (task, agent, function, "openrouter", model.split("/")[0], model, "github-actions",
             clock[0], clock[0], clock[0] + 60 if step < 156 else None,
             "pass" if step < 156 else None)).lastrowid
        token = WORKER_RUN_ID.set(run_id)
        try:
            res = budget.reserve("openrouter", model, "x" * 6000, 4000, task)
            if step % 11 == 0:
                budget.settle(res, None, None, duration=30.0, status="success")  # unreported
            elif step < 158:
                budget.settle(res, 1800 + 40 * (step % 7), 900 + 30 * (step % 5),
                              duration=8 + step % 9, status="error" if step % 23 == 0 else "success")
            # the last reservations stay in flight
        except ControlBlocked:
            continue
        finally:
            WORKER_RUN_ID.reset(token)
        clock[0] += 300
        if step < 156:
            store.db.execute("UPDATE worker_runs SET heartbeat_at=? WHERE id=?", (clock[0], run_id))
    clock[0] = now
    for i, (key, stage) in enumerate((("synthetic/caliber#273", "merge:ready"),
                                      ("synthetic/ledgerslab#13", "done"),
                                      ("synthetic/caliber#290", "review:1"),
                                      ("issue#281", "ready"))):
        store.upsert_task(key)
        store.db.execute("UPDATE tasks SET stage=? WHERE key=?", (stage, key))
    for run_id in store.db.execute("SELECT id FROM worker_runs WHERE finished_at IS NULL"):
        store.db.execute("UPDATE worker_runs SET heartbeat_at=? WHERE id=?", (now, run_id[0]))
    control.update({"project": "caliber", "paused": True}, "admin",
                   "pause Caliber while rulebook changes are reviewed", None)
    print(root)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/control-demo")
