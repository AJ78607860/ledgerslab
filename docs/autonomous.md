# Autonomous execution (Phase 1)
[Glossary of autonomous cycle terms](glossary.md)
[Proposed automated independent PR review design](automated-qa.md)

Give Ledger's Lab a task as a GitHub issue. When it is switched on, it does
the work without anyone dispatching that task.

## Giving it a task

- Open an issue with a clear title, the change you want and the acceptance criteria.
- Label it `agent-task` and `ready`.
- Add `priority` to put it first.
- Write `depends on #N` in the issue to order work; the task waits until #N is closed as completed.
- Add `hold` to pause it.

See [Writing agent tasks](writing-agent-tasks.md) for how to write one the agents can finish.

## What happens

1. **Discover.** The `ledgerslab` workflow lists open issues labelled
   `agent-task` and `ready`, written by a trusted id, not held (`hold`,
   `needs-aj`, `needs-human`, `design:needed`), with every `depends on #N`
   closed as completed. Issues labelled `priority` go first, then the oldest.
   Work already handed to a human, merged or closed by a maintainer is left alone.
   When a task's agent PR has been merged into `staging` or `main` by anyone,
   the runtime closes the issue as completed and removes `needs-human`, with a
   comment naming the PR; no model is called.
2. **Work.** Each eligible issue gets its own job; independent issues run in
   parallel. A job runs the existing three-vendor cycle: one model builds on
   `agent/issue-N` and opens a draft PR, a second model from a different vendor
   challenges and improves it, the third red-teams it (see below) and then
   verifies the exact head read-only. The
   runtime runs the tests itself in an offline container at every stage. Which
   model builds rotates from task to task; no model has a fixed role.
3. **Verify and merge to staging.** Agent PRs target the `staging` branch,
   which the runtime creates from `main` the first time. Once two independent
   reviews pass and repository CI is green on the exact verified commit, the
   runtime squash-merges that commit into `staging`, closes the issue as
   completed and keeps one PR open from `staging` to `main` titled "Promote
   staging to production", with a review requested from the issue's author.
4. **Production.** `main` changes only when a human approves and merges that
   promotion PR. The runtime can merge only into `staging`: its GitHub client
   refuses any other merge, and every run checks that `main` still requires a
   human approval with no bypass.
   See [Promoting verified work to production](promotion.md).
5. **Next.** When the job ends, the next queued issue starts. New or relabelled
   issues, a closed issue (a finished task wakes the next one, including any
   that depended on it), finished CI on an agent branch, a merge to `main`
   and an hourly sweep all wake the queue. GitHub's schedule is best effort
   (for this workflow it has not fired at all), so a run whose work did not
   all succeed, or that deferred work for budget, sweeps again itself after
   20 minutes, at most 12 times in a row, with only one requeue pending at a
   time; cancelling a run never requeues it. Every sweep re-checks every gate,
   stop switch and budget. With nothing eligible only the free discovery job
   runs and nothing is requeued. Every skipped issue and its reason is listed
   in the run summary.

A failed stage is retried, up to three attempts, with the same model.

## When a provider fails

Model calls ([`runtime/providers.py`](../runtime/providers.py)) retry only refusals that come before any generation: rate limits (HTTP 429), service unavailable (503), overload (529), and a connection that never opened (refused, or the name did not resolve). Up to three attempts, about 2 and 8 seconds apart with a little jitter. One budget reservation and one charge per call. Errors that may follow generation (500, 502, 504, 408, timeouts, resets, TLS failures) are not retried, so a call is never billed twice under one reservation; the stage-level retry handles those as before. Client errors fail at once.

There is no model fallback: a second model would be priced at the first one's rate and could change who did the work. A second key or route when OpenRouter itself is down needs administrator secrets and is not part of this.

## How an agent keeps its context

Each stage is one agent loop of at most `max_steps` turns ([`runtime/agent.py`](../runtime/agent.py)). To stop agents losing the thread on longer work:

- **Working notes.** Any action may carry a `note` (up to 400 characters): a plan, a fact found, what is left. The newest 12 notes are shown in full after every result, so they survive when older results are shortened. Notes cost no extra turn and are treated as untrusted model text; they are not published.
- **A budget, not a count.** The newest results are kept in full up to 48,000 characters (always at least the newest two); older ones are cut to 300 characters. Many small results stay visible; one huge file no longer pushes everything else out.
- **Stale reads.** A read of a file the agent changed afterwards is marked stale, so it works from the current file, not an old copy.

- **Handover between rounds.** When a build passes, its notes are signed into the journal with the result. If a reviewer or the red team rejects the change, the builder of the next round gets those notes with the findings, so it does not start from nothing. Reviewers, the red team and the verifier never see them: they stay independent.

- **Checkpoints within a stage.** If a build attempt runs out of steps, or finishes with failing tests, the runtime saves its unfinished work on a separate branch, `checkpoint/issue-N` (never the task branch), and signs that commit, its base and the builder's notes into the journal. The same vendor's next attempt, in the same round and on the same base, starts with that work back in its working tree, uncommitted, and is told so. The work is unverified: it is committed, tested, red-teamed and reviewed like any other. A checkpoint is never handed to another vendor, a pass, rejection, failover or recruit sets it aside, and a checkpoint that touches a protected or safeguard path is refused like any other commit.

Durable workers that survive the 55-minute job limit are next; see the long-running agents design.

## Running beyond GitHub Actions

To run tasks for hours rather than 55 minutes, and continuously rather than on GitHub's schedule, see the [durable worker](worker.md).

## Red team

Before final verification, every change faces a red team that tries to break
it. The red team is the vendor that wrote none of the change (neither the
builder nor the reviewer who may have edited it). It writes new pytest files
under `tests/redteam/`: failing tests or edge cases the change should handle
according to the task. It works in a scratch checkout of the exact head; it
can change nothing else and nothing it writes is pushed.

The runtime, not the model, decides whether the change broke. It runs the
attack tests itself in the same offline container as every other stage,
twice, and hermetically: no `conftest.py`, ini option or plugin from the head
is loaded, and the checkout cannot shadow `pytest` or any installed module, so
nothing a builder commits can skip, xfail or deselect an attack. Every
collected attack test must actually run: a skip, xfail or xpass is never a
clean pass. Known limit: the attack has to import the head's code, which then
runs inside the same test process, so deliberately malicious production code
(for example code that exits early or patches pytest when it detects a test
run) could still fake a pass. That would be plainly visible in the diff to the
final verifier and the human promotion review; reading positive evidence from
a report written outside the checkout is a possible follow-up. A **break** means the tests were collected cleanly and failed on both
runs. Then:

- the merge is blocked: the break is signed in the task's journal as a
  rejection, with the attack tests, and posted on the PR;
- the change goes back to its builder with the failing tests, exactly like a
  review rejection, and counts as a round (three rounds, then a recruit or a
  human, as above);
- every later red-team stage first re-runs every earlier break against the
  revised head, without a model call. If one still fails, the merge stays
  blocked. Only when all pass does a fresh red-team attack follow.

Only tests that pass cleanly on both runs let the task proceed. Tests that
fail on only one run (flaky) or cannot be collected are **inconclusive**:
neither a pass nor a break. The result is signed as inconclusive, the merge
stays blocked, nothing is counted as resolved, and the task gets `needs-human`
for a maintainer to review the evidence on the PR. The same applies when an
earlier break cannot be re-checked at the revised head: it stays unresolved
until it passes cleanly. The final verifier then checks the same
head the red team attacked, and the merge gate separately requires a red-team
pass recorded at that exact head (`red_team_could_not_break_head`). A task
already past review when this stage was added still gets its red team before
CI. Any attack test that fails twice counts as a break; whether the test itself
is right is enforced only by the red team's instructions, and a builder who
disputes one goes to a human at the round limit. The red team is one of the
task's three agents, not a fourth: its spend is
charged to the task's budget through the signed journal like every stage, and
the administrator's `function:verify` switches and budgets cover it. The
attack tests are Python/pytest; a break that is only an artefact of the
sandbox (no network, read-only source) is still counted, and a builder who
disputes a test says so in its summary for the human to decide after the round
limit.

When an independent reviewer rejects a change, the rejection and its findings
are recorded (signed on the issue, and as a comment on the PR). The change goes
back to its builder, who revises the same branch with those findings and
reruns the tests; a revision that changes nothing is refused. The revision is
then reviewed and verified again from scratch by the other two vendors, and CI
must pass on the new commit. Independence holds within every round: three
distinct vendors build, review and verify, and nobody reviews their own work.
Across rounds the same reviewer may check whether its findings were fixed. A
failed review is never skipped. The issue's completion comment states how many
rounds it took.

If a runner dies after pushing a commit but before signing the result, the
next pass sets that unsigned commit aside, restores the branch to the last
verified commit and retries the stage within its attempt limit. Unsigned work
is never adopted. After three rounds without a pass, if the stage still
fails after its retries, or if someone pushes to or edits the task mid-flight,
the issue gets `needs-human` and a comment saying why.

## The control

One repository variable, `LEDGERSLAB` (Settings → Secrets and variables →
Actions → Variables), holds JSON:

```json
{"on": true, "trusted_ids": [218475713]}
```

| Key | Meaning | If missing |
| --- | --- | --- |
| `on` | The switch | `false` |
| `trusted_ids` | GitHub user ids whose issues may be worked on | `LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS` |
| `weekly_usd` | Outer weekly safety ceiling; set once (spending is per task, see below) | `weekly_usd` in `LEDGERSLAB_PILOT_BUDGET` |
| `agents_weekly_usd` | The fixed part of `weekly_usd` the OpenRouter key may use; a key with a higher limit is refused. Only needed for QA on the AJ LLM Layer, which gets the rest ([Quadrahelm QA](quadrahelm-qa.md)) | No split; Layer QA stays off |
| `parallel` | Live task slots, 1–100 or `"auto"` | `"auto"` |
| `models` | Three OpenRouter model ids from different vendors | `LEDGERSLAB_PILOT_MODELS` |
| `key_label` | Label that identifies the OpenRouter key | `LEDGERSLAB_PILOT_KEY_LABEL` |

There is no budget figure in code. Paid calls are refused when no weekly budget
is configured. The OpenRouter key's own limit must not be above `weekly_usd`
and stays the hard ceiling across every run, so changing the figure here can
make spending stricter but can never raise what the provider will charge.
Unknown keys or malformed values stop all work rather than being ignored.

## Competing implementations

Label a task `compete` to have two vendors build it separately and merge only
the better one (`runtime/compete.py`). Duplicate work is intentional here, as
the engineering rules allow.

1. **Two separate builds.** Two of the three vendors each build the task from
   `staging` on their own branch (`agent/issue-N-compete-<vendor>-<attempt>`).
   Neither sees the other's work. Tests run in the offline container as usual.
2. **Blind judging.** The third vendor verifies each entrant read-only, one at
   a time, without being told that it is a competition.
3. **Scores.** The runtime scores each entrant out of 100:

   | Criterion | Points |
   | --- | --- |
   | Tests | 40 if the builder's and the judge's test runs both pass; otherwise disqualified |
   | Review findings | 40 if the judge passes it; a rejection scores 30 less 10 per finding |
   | Diff size | 20 for the smallest qualifying diff, otherwise 20 × smallest ÷ its size; an empty diff is disqualified |

   The higher total wins. Ties go to the smaller diff, then fewer findings.
4. **Recorded.** Every input and score is signed in the task's journal and
   posted as a table on the issue. The run report includes it too.
5. **Only the winner goes forward.** It is placed on `agent/issue-N` as the
   task's builder and goes through the normal cycle: two independent reviews by
   the other vendors, exact-head CI, merge into `staging`, and a human merge to
   `main`. The losing branch never gets a PR and is never merged. It is kept
   for audit. If neither entrant qualifies, nothing goes forward and the task
   gets `needs-human`.

**Budget.** The competition is charged to the task's own budget: both builds,
both judgings and any failed attempt. It may use at most 60% of that budget,
so the winner still has money for review rounds and a possible recruit. If
the share runs out, unfinished entrants forfeit. Stops, holds, administrator
controls and the OpenRouter key's limit apply to every competition stage. A
competition only ever starts a task: it never replaces work already in the
cycle. Consider a larger `size:` label or `Budget: $N` for compete tasks.

## Elastic workforce

Each eligible task has three vendor roles. Roles may run at different times.
The queue summary estimates affordable tasks, the current window of task slots
and the remaining demand. These are planning figures. Only execution records
show activity. A job closing an already merged issue can use no models at all.

The offline planner has no fixed team count. Live dispatch and the worker
supply a window of 1 to 100 tasks (automatic selects 100). Account capacity,
the queue, budget reservations and the provider key can further restrict work.
The source discovery page limit still applies. Increasing the window cannot
split an individual task into parallel work.

Both executors put zero-cost closures first, preserving the priority order
within closures and within builds. They admit the same prefix on each sweep. A task that
does not fit defers the remaining queue, including any cheaper items behind
it. Capacity and budget deferrals are counted separately. The existing bounded
requeue and worker poll rediscover current eligibility, dependencies and stops.
Deferred ids are diagnostics only. Each task still passes the live spend gate.

**Spending is per task.** Each task gets its own budget, sized to the task:

| Size | Budget | How it is decided |
| --- | --- | --- |
| small | $5 | short issue, up to three listed items |
| medium | $15 | up to about 3,000 characters and ten items |
| large | $40 | anything bigger |

A `size:small`, `size:medium` or `size:large` label overrides the estimate,
and a line `Budget: $N` in the issue sets an exact figure (capped at $1,000).
Every model call for the task is charged against its budget, across runs:
each signed stage result in the task's journal records its cost. When the
budget is spent, the task stops and a human decides. For reference, a small
docs task cost about $0.30 live and a three-round API task about $5.40.

`weekly_usd` is only an outer safety ceiling, set once: a team starts only
when its task's budget fits under it next to the other teams starting with
it, and tasks that do not fit wait. Each hosted run keeps its own ledger, so
this check cannot see what other runs spent this week: the OpenRouter key's
own limit is the real weekly enforcement and stays the hard cap on every call.
Parallel runs each check the key before every call, so at the limit the
overshoot is bounded by requests already in flight. Task costs in the journal
are the runtime's estimates from published prices, not the provider's bill.
A stage attempt that ends without a signed result (a crash or a failed stage)
is still charged to its task, at the task's average signed stage cost or $0.50
before there is one.

**Recruitment when stuck.** A team gets three review rounds. If reviewers
reject all three, the runtime may recruit one fresh builder: a reviewer who
found the defects (by track record where there is one, otherwise the most
recent critic), never the stuck builder. The recruit gets the whole review
history from every round, which is how agents pass knowledge to each other,
and has two more rounds. A recruit is taken on only while at least 40% of the
task's budget is unspent and that amount is still spendable under the weekly
ceiling and the OpenRouter key's limit; otherwise nobody is recruited. Recruitment is a signed journal record, at
most once per task. Every recruited round still needs two fresh independent
passes from the other vendors and exact-head CI, and the recruit can never
review its own work. The recruit starts afresh from `staging`: the stuck
builder's rejected commits are set aside, so when the stuck builder reviews
the new attempt it never reviews code it wrote. After that a human decides.

**Evidence.** `python -m runtime.workforce` runs a reproducible simulation
(synthetic tasks, fake models, the real round and recruitment state machine).
Against 60 synthetic tasks with task budgets, the fixed three-agent pipeline
merged 43 in 57.0 simulated hours. The elastic workforce at 48 agents merged
59 in 5.2 hours, 16 of them rescued by a recruit, at a lower cost per merged
task, and no task went over its own budget. The skills and costs are
synthetic: this shows the state machine is bounded and the mechanism helps,
not real-world throughput, which needs live evidence. A tight
budget defers tasks rather than overspending. `tests/test_autonomous.py`
checks these properties.

## Recovering without a person

A stuck task should not wait for a person unless only a person can decide.
The runtime recovers by itself in these bounded ways, all signed in the
task's journal on the issue:

- **Unreadable replies.** A model reply is read even when it wraps the action in
  prose or in several fenced blocks, or leaves regex and code escapes such as
  `\d` unescaped. Each reply that still cannot be read is counted by a fixed
  reason (`empty`, `no_json`, `unparsable`, `unclosed`, `no_action`,
  `truncated`) in the run's `agent_events`, never with the reply's text.
- **Unreadable replies do not use steps.** An empty, cut-off or malformed reply
  is answered with a request for one shorter JSON object and retried without
  using a step, at most 6 times per agent run (`MAX_FREE_RETRIES`); after that
  each one uses a step. Every call is still charged to the task budget.
  Autonomous code tasks get 40 steps per agent run; spend stays capped by the
  task budget and the weekly ceiling.
- **Reasons are signed and shown in Quadrahelm.** Each `passed`, `rejected` and
  `failed` record carries the counts of unreadable replies (`unreadable`), of
  actions the runtime refused (`refused`: `safeguard`, `protected`,
  `tests_failing`, `no_changes`, `missing_field`, `bad_value`,
  `unknown_action`, `other`) and of free retries. Quadrahelm shows them on the
  task's journal and in the event feed.
- **A spending limit pauses the task, it does not fail it.** When the task,
  weekly or total budget refuses a call mid-stage, the attempt is signed as
  `failed` with `budget: true`, a fixed reason (for example "the task budget
  ran out") and the cost the budget ledger recorded for it, even if the stage
  never reported one. It is not retried, because a retry cannot help. The task
  is paused as `budget`, and the stopped attempt is not counted, so raising
  the budget with a `Budget: $N` line and removing `needs-human` resumes the
  same stage with the work before it kept. Change only the amount: the task's
  journal is scoped to its instructions with the budget amount set aside
  (`task_scope` in `runtime/handover.py`), so its signed head, attempts and
  spend so far still count. Any other edit to the title or body is a new task
  with a new journal; if a pull request already exists, it then pauses as
  `pr-mismatch` for a person. Records signed before this scope existed are
  recognised when the text differs from today's only in that amount (whole
  dollars up to 1,000, or up to two decimal places under 100).
- **Failed attempts are signed.** When a stage attempt ends without a result
  (step limit, abandonment, failing tests, a runtime error), a `failed` record
  with fixed reason codes and its cost is signed. A runner that is killed
  leaves only its `start`; it still counts against the attempt bound.
- **Builder failover.** When the builder uses all 3 build attempts without a
  result, the build goes to a vendor that has not failed this task, at most
  twice per task (`MAX_FAILOVERS`). Before that, 30% of the task budget must
  still be unspent and spendable this week. Before any signed build, the new
  builder starts from the same empty head. After one (a revision round), it
  starts afresh from `staging`, as a recruit does, so the stuck builder never
  reviews its own commits. Either way it is told the signed reasons the earlier
  builders failed, and no vendor whose signed build is in the head may review
  it.
- **Retired PRs.** When a recruited builder starts afresh, the branch is reset
  to `staging` and GitHub closes the old PR. That PR is retired, not a
  maintainer's decision: it no longer blocks the task, and the recruit opens a
  new PR once it has a change. A PR that a person closed still stops the task.
- **Classified pauses.** When no bounded path is left, the task is labelled
  `needs-human` with the exact reason and a fixed class in a hidden marker
  (`builders-exhausted`, `stage-stalled`, `reviews-exhausted`, `pr-mismatch`,
  `budget`, `runtime-error`), so people and the Control Tower see why.
- **A stalled review stage can change vendors once per round.** When a reviewer, the red team
  or the final verifier reports one signed failure for empty or unreadable replies,
  or exhausts its attempts for other reasons, that stage can move once per round
  to another vendor that is still independent of the change, with a signed
  `reassign` record and a comment saying why. The vendor that could not finish
  never takes that stage again in that round. To provide reserves, set
  `LEDGERSLAB_WORKFORCE_MODELS` on the autonomous dispatcher to a comma-separated
  list of approved model IDs from distinct vendors. When set, it replaces the
  admin `models` setting (`LEDGERSLAB_PILOT_MODELS`) for autonomous dispatch, so
  it must list the whole workforce. The limit applies separately
  to each stage in each round. A second handoff is only simulated in tests pending separate approval.
  In that simulation, five vendors and two silent first reviewers
  leave a builder, a replacement reviewer and one independent vendor for
  the red team and final check. No spare remains for a red-team handoff
  on that same head.
  Manual pilots and missions retain their three-model configuration. With three vendors this is
  usually possible for the first review only: the red team and the final check
  must be done by a vendor that wrote none of the change, and often only one is
  left. Then the task pauses as `stage-stalled`, naming the vendor and its real
  reasons, instead of claiming that every review round was used.
- **A model that sends nothing usable is not paid again for the same change**
  (#193). One signed failure for empty or unreadable replies (the run's own
  limits, `runtime/policy.py`) ends that stage for the vendor, and the vendor is
  skipped by every later stage at the same head in that round. The stage goes to
  another independent vendor if one is left and the budget allows; otherwise the
  task pauses as `stage-stalled` before any further attempt. A failure for any
  other reason (tests, steps, a crash) keeps its attempts, and a new head clears
  the route.
- **Earlier pauses.** A task the runtime paused before this recovery existed
  is checked once against its signed journal. If a bounded path exists
  (failover, or a recruit's fresh start), the runtime removes its own
  `needs-human` label, says why, and continues. Otherwise it says the task stays
  with a person and never checks it again. A `needs-human` label a person
  applied, or any other hold, is never removed.

See [Troubleshooting stopped tasks](troubleshooting.md) for reply and refusal codes, pause states and how to resume a task.

## Safeguards agents cannot change

In this repository autonomous agents may write only what `AGENT_WRITABLE` in
`runtime/workspace.py` lists:

- Markdown documentation, except instruction files (`AGENTS.md`, `CLAUDE.md`,
  `GEMINI.md`, `CONTRIBUTING.md`) and the Founding Bible;
- Control Tower styles and bitmaps (`runtime/tower_assets/*.css`, `*.png`);
- the overview API (`runtime/overview.py`) and the classic `/tower` page and
  its script (`runtime/tower_assets/index.html`, `tower.js`), for the Control
  Tower dashboard work in issue #8. The overview API runs inside the Tower
  server process and the page runs in the signed-in session, so a verified
  agent change to any of these is never merged automatically, not even into
  `staging` (which runs live, signed in): the runtime labels the task
  `needs-human` and asks the maintainer to review and merge the PR;
- the tests for those (`tests/test_tower*.py`, `tests/test_overview*.py`).

Everything else is protected, including anything new or unlisted:

- the rest of the runtime;
- the Quadrahelm and Tower servers;
- every other script, HTML page or SVG served to the admin session (Quadrahelm,
  admin and sign-in pages), since HTML and SVG can carry scripts;
- test configuration, `conftest.py` and dependency lists;
- any Python file outside `runtime/` and `tests/`. A root `hmac.py` or
  `json.py` would otherwise shadow the standard library.

Writes to protected paths are refused, and so is any commit that touches
them, including a rename away from one and a file changed by test code. The
runtime also refuses to start when a file beside it shadows a
standard-library module. A test walks everything the paid runtime imports and
every file under `runtime/`, and fails if any of it is agent-writable beyond
that list.

Tasks that need protected files, such as a change to the Quadrahelm page or a
new script on `/tower`, need a human-authored pull request. `README.md` stays
writable but is given to agents as untrusted text. Protected files change only that way.

## Stopping

Any one of these stops new model calls at the next stage boundary:

- set `"on": false`;
- set the variable `LEDGERSLAB_STOP` to `true`;
- open any issue labelled `team:stop`;
- the signed control issue's master stop, if configured.

Add `hold` to an issue or its PR to pause just that task.

## Safeguards kept

- Production is protected: the runtime merges only into `staging`, and `main`
  must still require a human approval of the latest push.
- Paid work runs only from `.github/workflows/ledgerslab.yml` on `main`.
  Agents cannot write `.git/` or `.github/`.
- Three distinct vendors; nobody reviews their own stage; signed hand-offs on the
  issue; an unattributed branch or edited task stops the work.
- A red team that wrote none of the change attacks every head before final
  verification; a break the runtime reproduces blocks the merge.
- The pilot App must see only this repository, have exactly its scoped
  permissions and no ruleset bypass. `main` must require a human approval of
  the latest push and the `tests` check.
- Logs and summaries contain stages, vendors, booleans, counts and costs only.

The per-run environment approval of the manual pilot is the one gate removed:
the switch, the provider's spending cap, the stops and the human merge replace it.
Each run verifies that the paid environment deploys only from `main` and that
administrators cannot bypass it.

## Switching on

1. Merge the pull request that adds this page.
2. In Settings → Environments → `ledgerslab-paid-dispatch`, first make sure
   **Deployment branches and tags** allows only `main` (or only protected
   branches) and administrators cannot bypass, then remove **Required
   reviewers**. Each run checks this and refuses to start otherwise, because
   with no reviewer that branch rule is what keeps the paid credentials away
   from any other branch. Until reviewers are removed, every task still runs
   but waits for someone to approve it.
3. Create the `LEDGERSLAB` variable shown above.
4. Label a small issue `agent-task` and `ready`. The run summary of the
   `ledgerslab` workflow in the Actions tab shows the queue and every task's report.

Once required reviewers are removed, the manual `project-dispatch` workflow
refuses to run, because it still requires per-run approval. That is intended:
the autonomous workflow replaces it.

## Collective memory

The team keeps lessons that real outcomes support and a human has confirmed.
When an independent reviewer rejects a change, the builder corrects it, and a
later independent review, exact-head CI and the staging merge all pass, each of
the reviewer's findings is recorded as a **candidate lesson**. The lesson
records its source issue and PR, the merged commit, who raised it, how many
rounds it took, the files involved and a confidence score.

A candidate is still model text, so agents never see it until a maintainer on
the trusted list confirms it with a :+1: reaction on the lesson's comment, and no trusted
maintainer has given it a :-1: (a veto). Only then is it **validated**.
Reactions from anyone else, and other reactions from maintainers, never count. Before building a new task, the builder is given up
to five validated lessons that share at least two meaningful words with the
task, as advisory context below the binding engineering rules. The issue's
merge comment names the tasks whose lessons were used.

Findings that read like standing policy (dependencies, installing packages,
skipping or disabling tests or CI, workflows, permissions, secrets, tokens,
budgets, "always", "never", "for all future" rules) are not recorded. This
filter is defence in depth only, since wording can evade it; the human
confirmation is the control. Duplicate lessons are recorded once.

Lessons live as HMAC-signed comments by the runtime's App on one issue labelled
`ll-memory`, which the runtime opens (in staging mode only) the first time it
learns something. Unsigned, edited or third-party comments on that issue are
ignored, and lessons cannot change rules, permissions or budgets. To retire a
validated lesson, remove the :+1: reaction. For private repositories onboarded
later, lessons must stay in that tenant's own repository.
