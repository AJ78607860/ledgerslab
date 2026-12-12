# Lesson: why the agents could not finish #55 and #59

Date: 12 December 2026. Tasks: #55 (agent and model cohorts in `/api/overview`)
and #59 (stalled tasks in `/api/overview`). Outcome: every builder from three
vendors failed both tasks. The founder had Claude Code build both by hand in
PR #91, which passed all 413 tests first time.

## What happened

| | #55 | #59 |
|---|---|---|
| Budget used | about $15 over several restarts | about $10 over several restarts |
| Builders tried | Anthropic, Google, OpenAI, several times each | Google, OpenAI, Anthropic, several times each |
| Recorded failures | unreadable (empty) replies, "tests did not pass", step limit reached, abandoned | unreadable replies, step limit reached, "tests did not pass", abandoned |
| Earlier blocker | `runtime/overview.py` was a safeguard until #77 | same |

One Google attempt on #55 shows the pattern. It ran 40 steps: 18 reads, 8 searches, 2 edits and 16 empty replies. Its only finish was refused because tests were failing, and it ended at the step limit. That attempt cost $1.64.

## Root cause: the task was impossible as written

Adding any new field to `/api/overview` broke an existing test that agents are
not allowed to edit:

- `tests/test_hosting.py` asserted that the overview returned **exactly**
  `{active_agents, tasks, blockers, spend}`.
- Agents may edit `tests/test_overview.py` but not `tests/test_hosting.py`
  (`AGENT_WRITABLE` in `runtime/workspace.py`).
- Both issues required that all existing tests pass.

A correct implementation therefore always failed the full suite, and the
builder had no permitted way to fix it. Each retry, vendor hand-over and budget
increase spent more money on a task no agent could complete. The empty
replies and step limits made it worse, but were not the cause.

## What Claude Code did differently

1. **Ran the whole suite and read the failure.** The new fields passed their
   own tests and failed only `test_hosting.py`'s exact field list.
2. **Had permission to edit that test.** A human-reviewed PR may change any
   file. The fix was one line: require the core fields instead of an exact set.
3. **Worked from the code, not the issue text.** It read how the snapshot is
   built (`runtime/tower.py`) before writing, so names such as `active_seconds`
   and `usage.cost.value` were right first time.
4. **No step limit or vendor hand-over.** It worked within a single context.

Only points 1 and 2 mattered. The agents also ran the suite and saw the
failure, so point 2 was the real difference: permission to change the file
that was in the way.

## Changes made

- `tests/test_hosting.py` now requires the core overview fields rather than an
  exact set, so later overview fields (for example `proposals`, #95) do not
  repeat this.

## Rules for the future

- **Before an issue is labelled `ready`,** check that its acceptance criteria
  can be met by changing only agent-writable files. If a protected file must
  change too, a human makes that change first, or the issue says so and is
  built by a person.
- **Tests should pin the behaviour they protect, not every field.** Exact-set
  assertions on growing APIs block later work.
- **When tests fail in a file the builder may not write,** the runtime should
  stop the attempt and report "blocked by protected test `<file>`" instead of
  retrying and handing over to other vendors. This is proposed in a follow-up
  issue.
- **Repeated "tests did not pass" across vendors is a signal about the task,
  not the models.** After two vendors fail the same way, pause and ask a
  person rather than trying a third.
