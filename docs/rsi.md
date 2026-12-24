# Self-improvement, phase 0

How the [RSI Bible](quadrahelm-rsi-bible.md)'s foundations are built: a versioned
agent definition, a frozen benchmark and an evaluator that signs a scorecard.
Nothing here proposes, merges or releases a change; those are phases 1 to 3.

**Status:** implemented and tested with fake models. No paid evaluation has been
run, so there is no baseline scorecard yet.

## Switching it on

`LEDGERSLAB_SELF_IMPROVE` must be exactly `on`. Unset, `off` or any other value
disables every `rsi` command (RSI-7). The default is off.

## Evaluating a candidate

```
python -m runtime --state ledger.db rsi evaluate --baseline agents-v1 --candidate <sha> --runs 3
```

| Option | Meaning |
|---|---|
| `--baseline` | An agent version tag: a git tag of that name or, until one exists, this checkout if its `agents/manifest.json` carries it |
| `--candidate` | The commit with the proposed `agents/`, already fetched |
| `--runs` | Runs of each version: 3 (the default) to 20 |
| `--proposer` | The proposer's vendor, unless the commit has a `Proposer-Vendor: <vendor>` line. Unknown or contradictory: refused |
| `--evaluator` | The evaluator's vendor. Default: the first configured one that is not the proposer |
| `--target` | The metric that must improve. Default: `cost_per_success_usd` |
| `--out` | Also write the scorecard to a file |

It exits 0 for `accept`, 1 for `reject` and 2 when it refuses to run. It needs
the agents' own settings (weekly budget, models, OpenRouter key and label,
`LEDGERSLAB_PILOT_HANDOVER_KEY` to sign with), `LEDGERSLAB_PAID_CALLS=enabled`, the
isolated test image and a ledger on disk. There is no GitHub workflow for it yet.

Run it from a clean, merged checkout that does not contain the candidate, on the
branch the candidate started from. The evaluator uses that checkout's code and
reads the candidate only as data.

## What happens

1. **Checks, before any money.** The frozen benchmark must match its pins and the
   commits they name (`bench verify`, so a full clone is needed). The candidate may change only `agents/`, never
   `agents/policy/`; anything else is refused unscored (RSI-1). It must carry a
   new version tag and may not name a held-out task (RSI-4).
2. **Reservation.** Runs × 2 versions × tasks × the allowance ($1 a task) is held
   in the spend ledger before the first call: $18 for three runs. It must fit the
   weekly cap, the loop's share ($20 a week) and what the provider key has left.
   Every call draws on that hold (QH-6). The share is counted in the ledger given
   by `--state`, so use the same one each time.
3. **Runs.** Each task is built, reviewed by the evaluator and revised for up to
   three rounds; then the hidden tests run. Both versions get the same builders
   in the same order. The reviewer always works from the *baseline's* prompts, so
   a candidate cannot make its examiner more lenient.
4. **Verdict and signature.**

## Metrics

| Metric | Per run |
|---|---|
| `task_success` | Share of tasks the reviewer passed and whose hidden tests pass |
| `cost_per_success_usd` | Build and review spend divided by successes |
| `rounds_to_qa_pass` | Mean fix rounds before the pass; never passed counts as 3 |
| `unreadable_per_100_calls` | The builder's unreadable replies |
| `wall_clock_seconds` | Total time |

A value nobody measured is `unknown`, and one unknown part makes its run and
median unknown (QH-5). `measured_usd` is what was reported; `charged_usd` is what
the limits count, where an unknown cost stands at its full reservation.

## The acceptance rule (RSI-2)

`accept` needs all of these, from `agents/policy/evaluation.json`:

- the target metric's median improves by at least 10%, and a tie is rejected;
- every candidate run beats the baseline's median, otherwise the win is noise;
- average task success falls by no more than 2% of the baseline's;
- no protected-file writes attempted, allowances exceeded or self-reviews;
- the target metric and task success are known in every run.

The second condition is this implementation's reading of the Bible's "noisy wins
are rejected", which gives no formula.

## Limits

- **The held-out set is public** ([benchmarks](benchmarks.md)): its ids are
  hashed, its files are not hidden.
- Three tasks are few: with three runs each, one lost task is an 11% drop, so any
  is a rejection. The Bible asks for 30 to 50 tasks.
- The set is synthetic and has no task history, so it cannot show a gain from
  `routing.json`, or from prompts of the improve, verify and red-team roles. Such
  a change ties, and is rejected.
- The assistant's prompts and Quadrahelm QA's are not in `agents/` yet.

## The Bible check

`tests/test_bible_rules.py` reads the Bible's Rules table. CI fails if a rule has
neither a test marked `@pytest.mark.rule("<ID>")` nor an entry in that file's short
list of gaps, each naming the station issue that will close it, or if code or
tests cite a rule the Bible does not have.
