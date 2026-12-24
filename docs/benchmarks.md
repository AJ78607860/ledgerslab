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

| Task | Size | Kind | What it checks |
|---|---|---|---|
| `fix-paging` | small | bug fix | Finding and fixing an off-by-one error, plus the input checks the brief asks for |
| `feature-money` | small | feature | Implementing a specified function exactly, edge cases included |
| `docs-guide` | small | documentation | Writing a document to a required structure, reading the code for facts |
| `vat-rounding` | small | bug fix, accounting | Per-line VAT, rounded half away from zero (credit notes too), with no floats for money |
| `config-parse` | small | feature | A small format with quoting, comments and errors that name the right line |
| `ledger-post` | medium | feature, accounting, multi-file | Double-entry posting: a rejected journal changes nothing, and the trial balance always sums to zero |
| `bank-import` | medium | feature, parsing | Statement CSV: UK dates, bracketed negatives, quoted fields, duplicates and error line numbers |

The tests prove that each task is meaningful:

- the untouched repository fails its hidden tests;
- a reference solution (in `tests/bench_solutions/`, never in `bench/`)
  passes both the hidden and the visible tests;
- for the accounting tasks, a plausible but wrong solution (VAT rounded once
  on the total; a ledger that half-posts a bad journal) passes the visible
  tests and is caught by the hidden ones.

Add a task the same way: a folder in `bench/tasks/`, its reference solution
in `tests/bench_solutions/<id>/`, and, where a typical mistake exists, a
plausible wrong answer in `tests/bench_wrong/<id>/`.

## Frozen: pins, the public set and the held-out set

`bench/manifest.json` (version `quadrahelm-bench-v1`) freezes the set for
[self-improvement](quadrahelm-rsi-bible.md). It pins every task to the commit it was frozen at
and to digests of its brief, starting repository, visible tests and acceptance
tests, and pins every review case. `bench run` refuses to start if
the content of the public tasks or review cases differs from their pins. Only
`bench verify`, below, also checks the held-out items and the pinned commits.

- **Public set** (4 tasks and their 6 review cases): what `bench run` uses.
- **Held-out set** (3 tasks and their 2 review cases): kept for the
  evaluator, which comes in a separate change. The manifest, logs, ledgers and scorecards hold a hash of
  each id, never the id (RSI-4). `bench run` refuses a held-out task without
  naming it. Autonomous agents and the QA fixer can neither read, list nor
  search those folders, and the container their tests run in does not hold
  them (`LEDGERSLAB_HELD_OUT_WITHHELD=1` there tells the suite so). A change to
  one is left out of the diffs the autonomous team is shown, which say only how
  many files were withheld.

`python -m runtime bench verify` checks the whole set, held-out items included,
against the pins **and** against the content of each commit they name, and that
every item is in exactly one set. It is
free and needs a full clone. CI's checkout has no history, so run it whenever a
version is frozen.

**This is not secrecy.** The repository is public and the held-out tasks' files
are in it, so anyone can hash the folder names and see which they are, and a
model may have been trained on them. The hashes keep the ids out of text the
loop reads; they do not stop overfitting by themselves. A held-out set that is
really unseen needs new tasks written and kept in private storage.

Freezing a new version (adding or retiring tasks) is AJ's decision, in a pull
request that changes the version name. Do not say in the documentation which
tasks are held out.

## Review cases

Builders are half the story: a reviewer that passes a bad change, or rejects
a good one, costs as much. Each case in `bench/reviews/<id>/` is a benchmark
task with a change applied (`files/`), and `case.json` says what a good
reviewer does (`expect`: `pass` or `reject`) and, for us, what was planted
(`note`). The note is never shown to the model.

The model reviews exactly as the production verify stage does: it gets the
task and the diff, read-only, and can read files and run the visible tests.
Its verdict is `pass` or `reject`, and the runtime runs the tests itself
before it accepts a `pass`.

| Case | Expect | What it is |
|---|---|---|
| `vat-rounding-clean` | pass | Per-line rounding, half away from zero |
| `vat-rounding-total` | reject | Rounds once on the invoice total, banker's style |
| `ledger-post-clean` | pass | Validates the whole journal before posting |
| `ledger-post-partial` | reject | Posts lines as it validates them, so a bad later line leaves earlier ones posted |
| `feature-money-clean` | pass | Correct formatting |
| `feature-money-sign` | reject | `£-1.50` instead of `-£1.50` |
| `bank-import-clean` | pass | Correct import |
| `bank-import-brackets` | reject | An amount in brackets read as positive |

Every planted defect passes the visible tests, so a reviewer must read the
change against the task to catch it. The hidden tests prove that each defect
is real and each clean change is clean (`tests/test_bench.py`).

Per model the report gives accuracy, the share of defects caught, the share
of clean changes wrongly rejected, and cost per case.



```
python -m runtime bench run --list
python -m runtime bench run --paid --max-usd 10 --out base.json            # build tasks and reviews
python -m runtime bench run --suite review --paid --max-usd 5 --out r.json  # reviews only
python -m runtime bench run --paid --max-usd 10 --models a/x,b/y,c/z --out candidate.json
python -m runtime bench compare base.json candidate.json
```

**From GitHub (recommended):** Actions → `bench` → Run workflow, on `main`,
with a cap and a suite. It uses the agents' own secrets, paid environment and
isolated test image, so no key is ever handled by hand, and it keeps the full
results as the `bench-results` artifact for 90 days. Only `main` can run it.

A run gives every public task to every configured model as builder. It uses the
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
- `compare` exits 1 when, for any model run in both, the build pass rate,
  review accuracy or defects caught fall (`--max-pass-drop`, default 0), or
  the cost per pass rises by more than `--max-cost-rise` (default 20%). The
  two runs must use the same tasks and review cases.

## When to run it

Run a base, then a candidate, and compare, before:

- changing a model in `LEDGERSLAB_PILOT_MODELS`;
- changing a prompt or the agent loop (`runtime/agent.py`);
- changing a limit in `runtime/policy.py`, including reasoning caps.

Keep the result files with the change's pull request as its evidence.

## Limits

- Seven tasks are a start, not a verdict. Results on so few tasks are noisy,
  so read them with that in mind and keep adding tasks.
- Red-team cases (can the model write a test that exposes the defect?) are
  next.
- Model replies vary: for an important decision, run twice.

## Trying new models (Kimi, DeepSeek, Qwen, Mistral)

Every model goes through OpenRouter, on the same key. New vendors are known to the runtime: `moonshotai` (Kimi), `deepseek`, `qwen` and `mistralai`, alongside `openai`, `anthropic`, `x-ai` and `google`.

1. **Benchmark first.** Run Actions → `bench` on `main` with a cap. In `models`, list 2 to 8 OpenRouter model IDs, one per vendor, for example `anthropic/claude-sonnet-4.5,moonshotai/kimi-k2,deepseek/deepseek-chat,qwen/qwen3-coder,mistralai/devstral-medium`. Copy the exact IDs from openrouter.ai/models. Every task and review runs on each model, and the results artifact shows each one's cost and quality.
2. **Then the team.** The core team is three models from three different vendors (`LEDGERSLAB_PILOT_MODELS`). To bring a new model into real work, replace one of the three with it in that repository variable, or list extra reserve vendors in `LEDGERSLAB_WORKFORCE_MODELS` — when set, that list **replaces** `LEDGERSLAB_PILOT_MODELS` for the autonomous queue only (manual pilots and missions keep the three-model setting; the benchmark uses the 2 to 8 models given in its `models` input), so it must contain the whole workforce, not just the extras. A person makes those changes, not the runtime.
