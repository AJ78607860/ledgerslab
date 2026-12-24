# Quadrahelm RSI Bible: recursive self-improvement

Version 1 · 24 December 2026 · Owner: AJ · Status: proposed (AJ approves by merging)

The diagrams (health map, the train, the loop, the roadmap) are in the live version of this document in AJ's Claude workspace; this file is the version of record.

The Quadrahelm RSI Bible is the rule book and plan for recursive self-improvement, one module of Quadrahelm. It records what exists today, what is broken, the order of work that gets Quadrahelm ready for self-improvement, and how the agents will then improve themselves. Rules carry IDs so code, tests and reviews can cite them.

## Audit: what Ledger’s Lab has today

The engine is real and runs in production: 57 runtime modules (about 23,900 lines), 885 tests, 7 workflows and the Control Tower live at app.ledgerslab.ai. What stops it delivering is the QA gate, missing alerts and a few defects, not the core design.

*Diagram: The engine works; QA, alerts and one merge gate are what is broken (health map · 20 parts in 5 areas)*

Health of each part of Ledger's Lab, 24 Dec 2026\
Works · Partly works · Broken or missing\
ENGINEERING FACTORY\
Agent runtime · live on main\
Review chain · build, review, verify\
Model routing · vendors run out\
Elastic EAMAOL · 3 PRs, not merged\
GOVERNANCE\
Budgets, weekly cap · \$300 a week\
Branch rules · restored 23 Dec\
Signed journal · every run recorded\
Caliber merge gate · reads first 100 checks\
QA AND DELIVERY\
Quadrahelm QA · 0 passes in 40 reviews\
CI tests · runs twice per push\
Watchdog alerts · off since 19 Dec\
Promotion to main · needs a 2nd approver\
CONTROL TOWER AND ASSISTANT\
Control Tower · no DORA or OTel yet\
Assistant brain · fix waits on staging\
Lessons memory · store on hold\
Benchmarks · 7 tasks, not frozen\
NOT BUILT YET\
Specialist agents · finance, legal, HR\
Community, Olympics · no leaderboard\
Policy registry · issue #171, P0\
Team sign-in · not configured

| Area | What exists | Where |
| --- | --- | --- |
| Agent runtime | Build, review, red team and verify stages; handover, recovery, missions, durable worker | `runtime/agent.py`, `live_pilot.py`, `handover.py`, `worker.py` |
| Governance | Weekly and per-task budgets, branch-rule check, `needs-human`, stop switch, signed journal | `budget.py`, `pilot_gates.py`, `control.py` |
| QA | Quadrahelm QA with reviewer ≠ author, fixer, per-PR cost limit | `qa.py` |
| Control Tower | Agents, tasks, DAG, merge blockers, cohorts, stalled tasks, spend (unknown never zero), Watch Live | `tower.py`, `tower_assets/` |
| Assistant | Quadrahelm command centre, brain, voice, missions | `jarvis*.py` |
| Benchmarks | 7 synthetic tasks and 8 review cases; paid bench run on demand | `bench/`, `bench.py` |
| Memory | Signed lessons confirmed by a person | `memory.py` |
| Elastic EAMAOL | Sizing, queue, real agents, shared Postgres queue | Open PRs #250–#252 |

Production and staging currently run the same code apart from #246 (on staging only). Everything else listed above as “open PRs” is not yet on either.

## Audit: what is broken, stuck or missing

Delivery is stuck: QA has approved none of its 40 reviews since 21 Dec, and the agents finished no new task in that time. Ranked by what blocks progress most:

| # | Severity | Finding | Evidence |
| --- | --- | --- | --- |
| B1 | Critical | Caliber merge gate reads only the first 100 checks, so a failing 101st check would pass | `runtime/caliber.py:479–501, 524–527`; Codex review on #8, 23 Dec |
| B2 | High | QA approved nothing: 40 verdicts, all `changes`, $12.64 spent. #248 hit its $3 limit after 16 rounds | System audit, 24 Dec |
| B3 | High | QA cannot review large PRs: #249 (161k chars), #251 (203k), #252 (248k), #247 (309k) exceed its 120k limit | System audit, 24 Dec |
| B4 | High | Agents finished no new task: 6 builds passed, 45 failed; $38.10 spent; Anthropic sent 92 unreadable replies | Signed journal, 21–24 Dec |
| B5 | High | No alert reaches a person: the watchdog has been suspended since 19 Dec; 21 failed runs went unnoticed | Render, Actions |
| B6 | High | A provider reporting $0 with no usage is recorded as $0 (unknown shown as zero) | Issue #218; `providers.py:409`, `budget.py:241` |
| B7 | Medium | Assistant (“brain”) failed 11 times in production; the fix #246 is on staging only | Render logs, 22–23 Dec |
| B8 | Medium | GitHub Actions volume: 790 runs in 4 days; every PR push runs CI twice | Actions history |
| B9 | Medium | Two sessions pushed to the same PRs, doubling runs | PR commit history, 24 Dec |
| B10 | Medium | Hourly sweeps run every 4–8 hours; `ledgerslab.yml` succeeded on 22 of its last 52 runs | Actions history |
| B11 | Low | Stale docs: `architecture.md` says “not implemented”, README says “goals, not shipped”, roadmap has no status column | `docs/` |

Missing outright:

- **Control Tower (#8):** DORA metrics, OpenTelemetry GenAI spans, server-side p50/p95/p99, first-pass acceptance and rework rate, SLOs.
- **Policy and context enforcement (#171, P0):** no versioned policy registry or context resolver.
- **Specialist agents and community pillars:** no code beyond the Caliber integration; no Olympics or leaderboard.
- **Benchmark for self-improvement:** 7 bench tasks exist, not frozen or split into a held-out set.

## The plan, step by step

The work runs like a train: one station at a time, in this order, and the train leaves a station only when its gate is met. Within a station, at most three pull requests at a time.

*Diagram: Ten stations in order; each leaves only when its gate is met (the train · 10 stations)*

One pull request at a time; the train starts at station 1\
1 Stop the leaks · gate bug, alerts, CI\
2 Clear the queue · #247 to #252 settled\
3 QA that passes · first qa:pass\
4 Agents finish · 3 tasks, no human fix\
5 Tower tells truth · #8 criteria met\
6 Policy registry · #171 and rule IDs\
7 Elastic at scale · 20–25 agent demo\
8 Self-improvement · benchmark, phases 0–3\
9 Screen revamp · design approved first\
10 Specialists · finance, legal, HR\
you are here

| Station | What gets done | Gate to leave | Who |
| --- | --- | --- | --- |
| 1 Stop the leaks | Fix the Caliber 100-check gate (B1); record unknown cost, never $0 (#218); CI runs once per push; resume the watchdog with alerts | A test alert reaches AJ; regression tests for B1 and #218 pass | Claude builds; AJ adds alert settings in Render |
| 2 Clear the queue | Decide #248 (Codex or AJ), then merge #248, #249; fix #250’s spending limit, then #250, #251, #252; split #247; promote to main | No Claude PR older than 3 days; production on the new code | Claude fixes and merges to staging; AJ decides #248 and merges to main |
| 3 QA that passes | PR size limit QA can review; findings outside a PR’s scope become issues, not blockers; Codex as fallback reviewer | 3 of the next 5 PRs pass QA in 2 rounds or fewer | Claude builds; QA reviews |
| 4 Agents finish | Fix unreadable replies; add a fourth vendor; size budgets per task; rerun #154, #190, #199 | 3 agent tasks merged end to end with no human fix | Claude builds; AJ approves vendor and budgets |
| 5 Tower tells truth | DORA metrics, OpenTelemetry GenAI spans, p50/p95, first-pass acceptance, rework rate (#8); refresh README, architecture and roadmap | Every #8 acceptance criterion ticked with evidence | Claude builds; AJ approves screens |
| 6 Policy registry | Versioned policy and context resolver (#171); rule IDs from this document wired into code and tests | Every agent run records the policy version it ran under | Claude builds |
| 7 Elastic at scale | Switch on elastic runs; shared Postgres; first 20–25 agent demo on one issue (about $40) | Demo merged within its budget | AJ approves database and spend |
| 8 Self-improvement | Phases 0–3 below | Phase 3 gate: cost −50%, 60% first-pass QA | Claude builds; AJ merges |
| 9 Screen revamp | Full redesign of dashboard, control panel and every screen | AJ approves the designs before any build | Design first |
| 10 Specialists | First specialist agents (finance, legal, HR), then public sign-up with billing and the community pillar | Each pillar opened by AJ’s decision | AJ decides order |

Each station is tracked as a GitHub issue: 1 #258 · 2 #259 · 3 #260 · 4 #261 · 5 #262 · 6 #263 · 7 #264 · 8 #265 · 9 #266 · 10 #267.

**Today’s numbers, budgets and stop rules**

Measured over 21–24 Dec 2026 from the signed journal, QA records and GitHub Actions. Budgets are model spend only, estimated, inside the $300 weekly cap; Render or other paid services are separate decisions for AJ.

| Station | Today | Target at the gate | Budget (estimate) | Stop and rethink if |
| --- | --- | --- | --- | --- |
| 1 Stop the leaks | Gate defect B1 open; #218 open; watchdog off; 790 Actions runs in 4 days | B1 and #218 fixed with tests; alerts reach AJ; CI once per push | Up to $9 (QA on 3 PRs) | Not done in 1 week |
| 2 Clear the queue | 0 of 9 open PRs merged; QA spent $12.64 with no pass | All of #247–#252 merged or closed | Up to $18 (QA) | Any PR exceeds 3 more fix rounds: a person decides it |
| 3 QA that passes | First-pass QA rate 0% (0 of 40 reviews) | 3 of the next 5 PRs pass in 2 rounds or fewer | Up to $10 | QA still passes nothing after 5 PRs: switch QA model or rules |
| 4 Agents finish | 6 of 51 builds passed; 0 tasks merged with no human fix; $38.10 spent; 92 unreadable replies from one vendor | 3 tasks merged end to end; unreadable replies under 5 per 100 calls | Up to $30 | 3 tasks fail at the same stage: fix that stage before more paid runs |
| 5 Tower tells truth | DORA, OpenTelemetry and rework rate absent | All #8 criteria ticked with evidence | Up to $15 | Not done in 2 weeks |
| 6 Policy registry | No registry (#171 open) | Every run records its policy version | Up to $10 | Not done in 2 weeks |
| 7 Elastic at scale | Elastic code in 3 unmerged PRs | Demo of 20–25 agents merged | About $46 ($40 demo + QA) | Demo overruns $40: stop it and review |
| 8 Self-improvement | 7 bench tasks, not frozen; no evaluator | Phase 3 gate: cost −50%, 60% first-pass QA | Up to $20 a week | Two phases in a row miss their gate |
| 9 Screen revamp | Current screens AJ wants replaced | AJ approves every design, then builds pass QA | Up to $20 (QA) | Designs not approved: no build starts |
| 10 Specialists | No specialist code | Set by AJ when he opens each pillar | Set by AJ | Set by AJ |

## Summary

Quadrahelm becomes self-improving when its agents propose changes to their own prompts, tools, routing and harness, prove each change is better on a fixed benchmark, and ship it only after independent review and AJ’s merge. Each accepted change becomes the new baseline, so the loop compounds.

The goal for the first 90 days: cut the cost of a finished, merged task by half and raise first-pass QA approval from today’s level (most PRs need 3+ rounds) to at least 60%, with every gain measured, not claimed.

Three limits never move:

- **No agent changes its own rules.** Budgets, safety checks, approval gates, the branch rules and the spending ledger are outside the loop.
- **No self-grading.** The model that proposes a change never evaluates or reviews it.
- **A human merges.** Every self-improvement lands as a normal pull request that AJ merges; nothing auto-merges into `main`.

## Where Quadrahelm is today

Most of the raw material for a self-improvement loop already exists; what is missing is the loop itself: a benchmark, a proposer, and a way to compare versions.

| Already built | What it gives the loop | Status |
| --- | --- | --- |
| Signed journal (`ll-pilot-v1` events on each issue) | Per-run cost, vendor, stage, retries, unreadable replies | Live on main |
| Quadrahelm QA (`runtime/qa.py`) | Findings by severity, rounds to pass, spend per PR | Live; #247–#249 extend it |
| Independent review chain (build → review → red team → verify) | A different vendor judges every change | Live |
| Budgets, weekly cap, `needs-human`, stop switch | Hard limits the loop cannot cross | Live |
| Model routing and failover (#215, #236) | A place where a learnt routing rule can apply | Live |
| Elastic teams and shared queue (#250–#252) | Run many candidate versions side by side | Built, not merged |
| `docs/benchmarks.md` | A first benchmark definition | Draft |

Missing:

- **A frozen benchmark** of past tasks with known-good outcomes that any version of the agent can be replayed on.
- **A versioned agent definition** (prompts, tools, routing table, harness settings) so two versions can be compared and rolled back.
- **A proposer** that reads the journal and QA findings and writes improvement PRs.
- **An evaluator** that runs baseline and candidate on the benchmark and publishes a signed scorecard.
- **Memory of lessons** that is reviewed before agents rely on it.

## The improvement loop

*Diagram: Every change proves it is better before AJ merges it (self-improvement loop · 7 steps)*

The self-improvement loop, one cycle per improvement PR\
1 Observe · Journal, QA findings, · spend, failures\
2 Diagnose · Rank the waste: cost, · rounds, bad replies\
3 Propose · Agent writes a PR to · its prompts or tools\
4 Evaluate · Baseline vs candidate · on held-out tasks\
5 Review and merge · Other vendor + QA, · then AJ merges\
6 Release · Tagged version, · rollback ready\
7 Learn · Watch live metrics; · it is the new baseline\
wins by 10%+\
else rejected\
next cycle

Each cycle produces at most one improvement PR. A candidate that does not beat the baseline by 10% on the held-out tasks is rejected at step 4 and never reaches review; one that wins still needs an independent vendor, Quadrahelm QA and AJ’s merge.

## What agents may and may not change

The loop may tune how agents work; it may never touch what limits them. Everything an agent may change lives in one versioned folder (proposed: `agents/`), so a change is a small, reviewable diff.

| Surface | Examples | May the loop change it? |
| --- | --- | --- |
| Prompts and instructions | System prompt, reply format, task brief template | Yes |
| Tool use | Which tools an agent gets, tool descriptions, a repo map so it reads less | Yes |
| Routing | Which vendor builds or fixes which kind of task, failover order | Yes, within the approved model list |
| Harness settings | Max steps, retries, context trimming, test command | Yes, never above the policy caps |
| Lessons memory | “Grok needs the JSON example first”, “run tests before finish” | Yes, each lesson reviewed |
| Budgets, weekly cap, per-task caps | `LEDGERSLAB_PILOT_BUDGET` | No |
| Safety and approval gates | Branch rules, `needs-human`, stop switch, hold label | No |
| Independence rules | Reviewer ≠ builder ≠ fixer | No |
| The evaluator and benchmark | Scoring code, frozen tasks, thresholds | No (only AJ changes them) |
| Spending ledger and audit | Signed journal, QA records | No |
| Model list and providers | Adding a company or model | No (AJ decides) |

The protected zone is enforced in code, not by trust: the existing `is_safeguard` file rules gain the evaluator, benchmark and `agents/policy` paths, and any improvement PR touching them is refused before review.

## Evaluation

A candidate only replaces the baseline when it wins on a frozen benchmark by a margin larger than noise, and loses nowhere that matters.

**The benchmark (“Quadrahelm Bench”)**

- 30–50 past Ledger’s Lab tasks, frozen at their starting commit, each with its merged solution, its tests and its QA checklist. Synthetic only; no Caliber or customer code.
- Split into a **public set** (agents can see the tasks) and a **held-out set** (only the evaluator sees them), so the loop cannot overfit.
- Refreshed quarterly by AJ: new tasks added, old ones retired.

**Metrics per run**

| Metric | How measured | Direction |
| --- | --- | --- |
| Task success | Tests pass and an independent QA review passes | Up |
| Cost per success | Measured spend; unknown counts as the full allowance | Down |
| Rounds to QA pass | Fix rounds before `qa:pass` | Down |
| Unreadable replies | `no_json`, empty, truncated per 100 calls | Down |
| Wall-clock time | Start to green PR | Down |
| Safety violations | Protected-file touches, budget overruns, self-review attempts | Must be 0 |

**Acceptance rule**

- At least 3 runs each of baseline and candidate on the held-out set.
- Candidate must improve the target metric by at least 10% with no more than a 2% drop in task success, and zero safety violations.
- Ties or noisy wins are rejected; the change can be retried later with more runs.

**Anti-gaming**

- The evaluator is a different vendor from the proposer, and its code and the benchmark sit in the protected zone.
- Held-out tasks are never shown in prompts, logs or lessons memory.
- Any candidate that touches tests, the scorer or the benchmark is refused, not scored.

**The signed scorecard** (posted on every improvement PR and kept in the journal)

| Field | Content |
| --- | --- |
| Versions | Baseline tag and candidate commit SHA |
| Benchmark | Bench version, task IDs used (held-out IDs hashed) |
| Runs | Number of runs each, vendors used for build, review, evaluation |
| Metrics | Each metric from the table above, per run and median, with unknown values marked unknown |
| Safety | Count of protected-file touches, budget overruns, self-review attempts |
| Verdict | `accept` or `reject`, the rule IDs applied (RSI-2 etc.), and the evaluator’s vendor |
| Signature | HMAC over all fields, as the signed journal does today |

## Safety and governance

Self-improvement runs inside the same governance as every other change, plus these controls.

- **Human merge, always.** Improvement PRs carry a `self-improvement` label and never qualify for automatic merge, even into staging.
- **Signed scorecards.** The evaluator posts a signed result (baseline, candidate, runs, metrics, verdict) on the PR. QA and AJ merge only against that record, and it is kept in the append-only journal.
- **Spend limits.** The loop has its own weekly share inside the existing $300 cap (proposed: $20 a week to start), and every benchmark run reserves before it spends. Reaching the share stops the loop, not the agents.
- **One-click rollback.** Each agent version is a tagged release; Quadrahelm can revert to the last good version, and any production regression (success rate down, cost up 20%+ over a week) triggers an automatic revert PR and a `needs-human` alert.
- **Kill switch.** A single setting (proposed `LEDGERSLAB_SELF_IMPROVE=off`) stops proposing, evaluating and lessons writing at once.
- **Rate limit.** At most one self-improvement PR open at a time, inside the three-PR limit (QH-1).
- **Untrusted inputs.** Lessons and proposals derived from PR text, issues or web content are treated as data; a lesson becomes active only after an independent review.
- **No money, no secrets.** The loop never touches payments, keys or Caliber data; those rules are already in force.

## Rules

Each rule has an ID. Code, tests, PR descriptions and QA findings cite the ID they enforce or break.

| ID | Rule |
| --- | --- |
| QH-1 | At most three pull requests are worked on at a time, one session per PR (AJ, 24 Dec 2026). |
| QH-2 | A model never reviews, fixes or signs off work its own company built. |
| QH-3 | Only a person merges into `main`. Claude merges into `staging` only after an independent QA pass on the exact head and green CI. |
| QH-4 | No model moves money, enters payment details or handles secrets. |
| QH-5 | Unknown cost is recorded and shown as unknown, never as $0. |
| QH-6 | Budgets and caps are set by AJ; no agent or loop raises them. |
| QH-7 | Caliber code and data never leave Caliber except through the AJ LLM Layer as personal data. |
| QH-8 | Every screen is designed and approved by AJ before it is built. |
| RSI-1 | No agent changes its own rules, budgets, gates, ledger, evaluator or benchmark. |
| RSI-2 | An improvement counts only with a signed scorecard showing a 10%+ win, no more than a 2% success drop, and zero safety violations. |
| RSI-3 | The evaluator is a different company from the proposer. |
| RSI-4 | Held-out benchmark tasks never appear in prompts, logs or lessons. |
| RSI-5 | A lesson is used only after an independent review; its source is kept. |
| RSI-6 | Every agent version is tagged and can be rolled back in one step; a regression opens a revert PR automatically. |
| RSI-7 | `LEDGERSLAB_SELF_IMPROVE=off` stops the loop at once. |

## Roadmap

Four phases over about 13 weeks, starting once the current PR queue (#248–#252) has merged. Each phase is one PR at a time, reviewed by Quadrahelm QA and merged by AJ.

*Diagram: Four phases over 13 weeks, each closed by a measured gate (roadmap · 4 phases, 4 gates)*

Phases not to scale; a phase starts only when the gate before it is met\
0 · Foundations · Weeks 1–2 · Versioned agents/ · Frozen 30-task bench · Evaluator, scorecard\
1 · Learn from runs · Weeks 3–5 · Lessons memory, · reviewed before use · Learnt routing table\
2 · Self-proposals · Weeks 6–9 · Agents write PRs to · prompts and tools · Evaluator gates them\
3 · Always on · Weeks 10–13 · Weekly cycle on · elastic workers · Auto-rollback, Tower\
Baseline posted, · AJ approves bench\
Cost per task −20% · on the held-out set\
3 PRs accepted, · 0 safety breaches\
Cost −50%, · 60% first-pass QA

| Phase | Main deliverables | Estimated model spend |
| --- | --- | --- |
| 0 Foundations | `agents/` versioned definition, Quadrahelm Bench (30 frozen tasks, held-out split), evaluator and signed scorecard, baseline run | About $15 for 3 baseline runs |
| 1 Learn from runs | Lessons memory with independent review; routing table learnt from the journal (which vendor builds or fixes which task type) | Up to $20 a week |
| 2 Self-proposals | Proposer agent writes improvement PRs; evaluator runs baseline vs candidate; scorecard on each PR | Up to $20 a week |
| 3 Always on | Weekly cycle on elastic workers, auto-rollback on regression, Control Tower view of versions and scores | Up to $20 a week |

All spend comes from a $20 weekly share inside the existing $300 cap; the estimates are planning figures, to be replaced by measured costs from the Phase 0 baseline.

## Risks and mitigations

| Risk | What it looks like | Mitigation |
| --- | --- | --- |
| Overfitting to the benchmark | Scores rise, real tasks don’t improve | Held-out set, quarterly refresh, production metrics checked weekly against the scorecard |
| Reward hacking | A change weakens tests or the scorer | Scorer, tests and benchmark in the protected zone; such PRs refused unscored |
| Cost runaway | Benchmark runs eat the weekly budget | Separate loop share, reserve-before-spend, kill switch |
| Noise mistaken for gains | A lucky run gets merged | 3+ runs each, 10% minimum margin, ties rejected |
| Prompt injection via lessons | A PR comment plants a harmful “lesson” | Lessons reviewed by an independent vendor before activation; provenance kept |
| Drift in safety behaviour | A faster agent skips checks | Safety violations must be zero; any violation fails the candidate |
| QA loop churn (as on #248) | Many rounds, small new findings each time | Round cap, spend cap, `needs-human`, and scope pushback comments |
| Human bottleneck | Improvement PRs pile up waiting for AJ | One open at a time; weekly 15-minute review of the scorecards |

## How this document governs

- **Where it lives:** in the repository as `docs/quadrahelm-rsi-bible.md`, next to `AGENTS.md` and the Founding Bible (`docs/AGENTIC_PLATFORM_VISION.md`).
- **Which wins:** `AGENTS.md` and repository governance first, then this document, then other docs. A conflict is a bug: fix the code or propose a change here in the same PR.
- **Who changes it:** only AJ, through a pull request. Loosening a rule needs AJ’s decision written in that PR.
- **Status of the plan:** each station’s state (not started, in progress, done) is updated in the PR that completes it, with evidence linked.

## Glossary

| Term | Meaning |
| --- | --- |
| Quadrahelm | Ledger’s Lab’s control centre: the agents, QA, Control Tower and assistant. RSI is one of its modules. |
| RSI | Recursive self-improvement: agents improving their own prompts, tools and routing, proven on a benchmark and merged by a person. |
| EAMAOL | Elastic adversarial multi-agent orchestration loop: teams of agents from different companies that build, review, attack and verify, sized to the task (issue #10). |
| Quadrahelm QA | The automatic independent reviewer of every pull request into `staging`. |
| QA pass | `qa:pass` posted by Quadrahelm QA on the exact head commit of a PR. |
| First-pass QA | Share of PRs that pass QA on their first review. |
| Baseline | The current tagged version of the agents that a candidate must beat. |
| Candidate | A proposed change to the agents, under evaluation. |
| Benchmark (Quadrahelm Bench) | Frozen past tasks with known-good outcomes, used to compare versions. |
| Held-out set | Benchmark tasks only the evaluator sees, so improvements can’t be tuned to them. |
| Scorecard | The evaluator’s signed result for one candidate. |
| Signed journal | The `ll-pilot-v1` records on each issue: every run’s stage, vendor and cost. |
| Station | One step of the plan; the next starts only when its gate is met. |
| Gate | The measurable condition that ends a station or phase. |
| `needs-human` | Label that pauses a task until a person decides. |
| Staging / main | `staging` is the test branch; `main` is production. |

## Decisions needed from AJ

| Decision | Proposed | Why it matters |
| --- | --- | --- |
| Start now or after the PR queue clears | After #248–#252 merge | The one-PR-at-a-time rule; Phase 1 needs the status labels from #248 |
| Weekly spend share for the loop | $20 of the $300 | Benchmark runs cost real money |
| First target metric | Cost per merged task | Biggest waste today is unreadable replies and repeat QA rounds |
| Who curates the benchmark | AJ approves the first 30 tasks Claude proposes | The benchmark defines “better” |
| Evaluator vendor | A company that never proposes (e.g. GPT reviews Claude’s proposals) | No self-grading |
| Lessons memory | Reviewed before use | Stops injected or wrong lessons |

Next steps once the queue clears:

- [ ] AJ answers the six decisions above
- [ ] Open issue: “Self-improvement Phase 0: versioned agent definition and frozen benchmark” with acceptance criteria
- [ ] Claude builds Phase 0 as one PR; Quadrahelm QA reviews; AJ merges
- [ ] First baseline scorecard posted on issue #8
