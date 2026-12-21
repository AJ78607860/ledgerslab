# Agent economics

On 19 December 2026 three small tasks (#128–#130) cost $13.72, and about 30%
of it was waste:

- one model's empty replies, retried three times on the same vendor;
- every stage resending the whole conversation to top-tier models;
- a build that left too little budget for the stages after it.

None of these was a one-off. The runtime had no control loop: models,
budgets and retry limits were set by hand, and nothing durable recorded which
model used what, or why money was wasted. This document describes how the
runtime now governs cost and reliability, and what comes next.

## The three phases

1. **Foundation (this change):** measure every stage, one policy layer,
   budget shares, prompt caching and reasoning caps.
2. **Learning:** a benchmark set that every change to models, prompts or
   policy must pass on cost and quality, then a router that sends each stage
   to the cheapest model that has met the bar, within the three-vendor rules.
3. **Scale:** a planner that splits large goals into tasks sized for one
   builder, a maintained map of each repository, the durable worker
   ([worker.md](worker.md)) and budgets shared across many parallel tasks.

Targets: waste under 10% of spend, a cost per merged change for each task
size (set from phase-one data), and first-time success rising month on month.

## One policy layer

Every limit that governs cost and reliability lives in
[`runtime/policy.py`](../runtime/policy.py), with its reason. It holds no
state and changes no settings.

| Rule | Value | Why |
|---|---|---|
| Empty replies in a row | 4 | A model returning nothing is not working the task. |
| Empty replies in one run | 6 | #128's model mixed 17–21 empty replies with real ones, so the in-a-row limit never fired. |
| Unreadable replies in one run (empty, cut off, malformed) | 10 | Every one is billed. |
| Build attempts for a model that stopped for those reasons | 1 | The build fails over to another vendor at once, instead of paying for the same model three times. |
| Review, red-team or final-check attempts for a model that stopped for those reasons | 1 | #182 (#193): one vendor sent nothing usable to three review and three red-team attempts at one head, $1.43 and no red-team verdict. The vendor is not paid again for that head in that round, at that stage or a later one. The stage is handed on once to a vendor still independent of the change; if none is left, or the task's budget is spent, the task pauses before any spend. A new head clears it. One unreadable reply never counts. |
| Share kept back for each later stage | 10% each for review, red team and verify | A costly build cannot starve the stages after it. Unused money rolls forward. A build that would need the later stages' share stops with a budget pause, before the reviews are starved. |
| Hidden reasoning cap | 50% of the reply allowance, for `google` by default | A reasoning model can spend its whole allowance thinking and return nothing, which is still billed. Set `LEDGERSLAB_REASONING_CAP_VENDORS` (comma-separated, or `none`). |
| Explicit prompt caching | `anthropic` | Anthropic caches only marked prompts. The others cache stable prefixes on their own. |

## The router (phase two, first part)

[`runtime/router.py`](../runtime/router.py) replaces rotation for a task's
**first build**. It reads the signed records of the 30 most recent agent tasks
(the `econ` numbers and outcomes above) and works out, for each vendor:

- **Benched:** at least 3 recent build attempts, with half or more ending
  because its model stopped working. A benched vendor never builds first. It
  still reviews, because the three-vendor rules need it, but it goes last for
  the first review.
- **Preferred:** the lowest expected cost per passed build. That is (its build
  spend plus one average attempt's cost) divided by (its passed builds plus one
  average attempt's pass rate). An untried vendor therefore scores the average:
  better than a poor record, worse than a good one. Ties go to the vendor with
  more evidence.
- **Exploring:** every fifth task, and whenever there are fewer than 6 recent
  build attempts in all, it keeps the old rotation (skipping benched vendors),
  so every vendor goes on being measured.

It only orders preferences. Independence, attempts, failover, reassignment
and every gate are unchanged, and an operator's `agent:<vendor>` label still
wins. If the history cannot be read, the task simply rotates. The choice and
its reason appear in the run's report as `routed`.

Not yet: routing review stages by measured quality, which needs the benchmark
set to judge reviews, and benching a vendor for the whole team.

The [benchmark set](benchmarks.md) checks a change to models, prompts or
policy on fixed tasks before it goes live.

## Measuring every stage

Every settled stage record in a task's signed journal (passed, failed,
rejected, red-team break or inconclusive) now carries an `econ` block, holding
numbers and validated model IDs only, never text:

- `calls`;
- tokens: `input`, `cached`, `cache_write`, `reasoning` and `output`;
- the exact `models` that answered;
- `steps` and `unreadable` replies.

The dollars were already signed. Because the numbers are signed too, they
survive every run, including on GitHub Actions, where each run's own ledger is
discarded.

## The report

```
python -m runtime economics --issues 128,129,130
python -m runtime economics --recent 30
```

It reads each task's verified records, from any version of the task, and
reports spend by stage, vendor, model and task. It gives calls and tokens, the
cached share of input, the money spent on failed attempts (`failed_usd`,
`waste_share`), and how much of that was a model not working
(`broken_model_usd`). Records from before this change count their dollars but
not their tokens. Their token fields are `null`: unknown, not zero.

It needs the GitHub App and the handover signing key, as the workflow does.

## Prompt caching

Anthropic models, directly or through OpenRouter, get two cache markers:

- the system prompt;
- the newest turn, from the second call onwards.

Each call then reads everything before the newest turn from the cache. Other
vendors cache stable prefixes themselves. The runtime keeps earlier turns
unchanged where it can: older tool results are shortened only once, at the
budget boundary, so the prefix stays the same from one call to the next.
`cached_share` in the report shows whether it is working.

OpenRouter is asked to report what it actually charged for each call, and the
runtime records that figure, cache discounts included. Before, every input
token was priced at full rate from the local price table. Direct providers are
still priced from the table, which errs high, the safe side for budgets.
