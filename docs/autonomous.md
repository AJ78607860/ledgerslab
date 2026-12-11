# Autonomous execution (Phase 1)

Give Ledger's Lab a task as a GitHub issue. When it is switched on, it does
the work without anyone dispatching that task.

## What happens

1. **Discover.** The `ledgerslab` workflow lists open issues labelled
   `agent-task` and `ready`, written by a trusted id, not held (`hold`,
   `needs-aj`, `needs-human`, `design:needed`), with every `depends on #N`
   closed as completed. Issues labelled `priority` go first, then the oldest.
   Work already handed to a human, merged or closed by a maintainer is left alone.
2. **Work.** Each eligible issue gets its own job; independent issues run in
   parallel. A job runs the existing three-vendor cycle: one model builds on
   `agent/issue-N` and opens a draft PR, a second model from a different vendor
   challenges and improves it, a third verifies the exact head read-only. The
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
5. **Next.** When the job ends, the next queued issue starts. New or relabelled
   issues, finished CI on an agent branch, a closed dependency and an hourly
   sweep all wake the queue. With nothing eligible only the free discovery
   job runs.

A failed stage is retried, up to three attempts, with the same model.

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
| `weekly_usd` | Weekly budget for model calls | `weekly_usd` in `LEDGERSLAB_PILOT_BUDGET` |
| `parallel` | Tasks running at once (1–5) | 2 |
| `models` | Three OpenRouter model ids from different vendors | `LEDGERSLAB_PILOT_MODELS` |
| `key_label` | Label that identifies the OpenRouter key | `LEDGERSLAB_PILOT_KEY_LABEL` |

There is no budget figure in code. Paid calls are refused when no weekly budget
is configured. The OpenRouter key's own limit must not be above `weekly_usd`
and stays the hard ceiling across every run, so changing the figure here can
make spending stricter but can never raise what the provider will charge.
Unknown keys or malformed values stop all work rather than being ignored.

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
to five validated lessons that share at least one meaningful word with the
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
