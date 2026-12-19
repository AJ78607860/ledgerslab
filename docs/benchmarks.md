# Benchmark set

A fixed set of tasks that every change to models, prompts or policy must pass
on **quality and cost** before it goes live. It is phase two of the
[agent economics](agent-economics.md) strategy: the router learns from live
tasks, and the benchmark set checks a change before it reaches them.

Code: [`runtime/bench.py`](../runtime/bench.py). Tests: `tests/test_bench.py`.

## The tasks

Each task lives in `bench/tasks/<id>/`:

| Part | What it is |
|---|---|
| `task.json` | The brief the agent gets, its size and kind, the visible test command and the acceptance command |
| `repo/` | A small working repository, with visible tests |
| `accept/` | Hidden acceptance tests. They are copied in only **after** the agent has finished, so it cannot see or game them |

| Task | Kind | What it checks |
|---|---|---|
| `fix-paging` | bug fix | Finding and fixing an off-by-one error, and the input checks the brief asks for |
| `feature-money` | feature | Implementing a specified function exactly, edge cases included |
| `docs-guide` | documentation | Writing a document to a required structure, reading the code for facts |

The tests prove that each task is meaningful: the untouched repository fails
its hidden tests, and a reference solution (kept in `tests/`, not in
`bench/`) passes them. Add tasks the same way, with a reference solution and
that test. Representative tasks from real work, such as Caliber-style
accounting rules, are the next to add.

## Running it

```
python -m runtime bench run --list
python -m runtime bench run --paid --max-usd 10 --out base.json
python -m runtime bench run --paid --max-usd 10 --models a/x,b/y,c/z --out candidate.json
python -m runtime bench compare base.json candidate.json
```

A run gives every task to every configured model as builder. It uses the
production agent loop and the [policy](../runtime/policy.py), and for each
task it records:

- whether the hidden tests passed;
- cost, calls and tokens (input, cached, reasoning and output);
- steps, unreadable replies, time and the failure reason.

Per model it reports the pass rate, spend, cost per pass, waste share and
cached share.

- Paid runs need `--paid`, `LEDGERSLAB_PAID_CALLS=enabled`, the OpenRouter
  key and label, and `--max-usd` (any positive amount you choose; the
  OpenRouter key's own limit still applies). The run stops when the cap is
  reached. It is recorded in the `--state` store, so it also counts towards
  that store's weekly spend.
- Hidden tests run through the production workspace: isolated in Docker when
  `LEDGERSLAB_TEST_IMAGE` is set, otherwise as a subprocess without
  credential-looking environment variables.
- `compare` exits 1 when, for any model run in both, the pass rate falls
  (`--max-pass-drop`, default 0) or the cost per pass rises by more than
  `--max-cost-rise` (default 20%). The two runs must use the same tasks.

## When to run it

Run a base, then a candidate, and compare, before:

- changing a model in `LEDGERSLAB_PILOT_MODELS`;
- changing a prompt or the agent loop (`runtime/agent.py`);
- changing a limit in `runtime/policy.py`, including reasoning caps.

Keep the result files with the change's pull request as its evidence.

## Limits

- Three small tasks are a start, not a verdict. Results on so few tasks are
  noisy, so read them with that in mind and add tasks.
- It measures building. Review, red-team and verify quality need tasks with
  planted defects (next).
- Model replies vary: for an important decision, run twice.
