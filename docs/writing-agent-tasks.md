# Writing agent tasks the agents can finish

This guide helps you write issues that the autonomous agents can complete, so
the queue stays full without wasting budget. For how the runtime works, see
[autonomous execution](autonomous.md) and the [JARVIS command centre](jarvis.md).

## Labels and lines the runtime reads

| Label or line | Effect |
| --- | --- |
| `agent-task` | Marks the issue as work for the agents. |
| `ready` | Says the issue is fit to start. Both labels are needed. |
| `priority` | Puts the task ahead of others; otherwise the oldest goes first. |
| `hold` | Pauses the task. `needs-aj`, `needs-human` and `design:needed` also hold it. |
| `depends on #N` | A line in the issue. The task waits until #N is closed as completed. |
| `Budget: $N` | A line in the issue that sets the task's budget in US dollars. |
| `agent:<vendor>` | Prefers that vendor's model to build or fix. |
| `reviewer:<vendor>` | Prefers that vendor's model to review. |

The `agent:` and `reviewer:` labels are a preference, not a guarantee. JARVIS
adds them when you deploy an agent onto a task or pull request. Only issues
written by a trusted id are picked up.

## Which files agents may change

In this repository agents may change only the paths allowed by `AGENT_WRITABLE`
in `runtime/workspace.py`:

- `runtime/tower_assets/*.css` and `runtime/tower_assets/*.png` (file names of
  letters, digits, `_`, `.` and `-`; SVG is excluded because it can script)
- `tests/test_tower*.py` and `tests/test_overview*.py`
- `runtime/overview.py`
- `runtime/tower_assets/tower.js` and `runtime/tower_assets/index.html`
- Markdown documentation (`.md`) in any directory

Three of these are in `HUMAN_REVIEWED`: `runtime/overview.py`,
`runtime/tower_assets/tower.js` and `runtime/tower_assets/index.html`. They run
in the Tower server or the signed-in page, so a person must approve any agent
change to them before it is merged, even into staging.

Everything else is a safeguard that only humans change. That includes the rest
of `runtime/`, other tests, test configuration, dependency lists, `.github/`,
any path starting with a dot and the governance files (`AGENTS.md`, `CLAUDE.md`,
`GEMINI.md`, `CONTRIBUTING.md` and `docs/AGENTIC_PLATFORM_VISION.md`), even
though they are Markdown.

If the list in `runtime/workspace.py` changes, trust the code over this page.

## Check before you label `ready`

From the [lesson of 12 December 2026](lessons/2026-12-12-overview-cohorts-and-stalled.md):
before an issue is labelled `ready`, check that its acceptance criteria can be
met by changing only agent-writable files. If a protected file must change too,
a human makes that change first, or the issue says so and a person builds it.
An agent cannot finish a task that needs a safeguard, and every attempt spends
budget.

## Sizing

Each stage (build, challenge, red-team, verify) has a limited number of steps.
The default is `max_steps` in `runtime/agent.py`. A large task runs out of steps
before it is finished. So:

- Ask for one small, testable change per issue.
- Name the files to change and the test that proves it.
- Split larger work into several issues and order them with `depends on #N`.
- Set `Budget: $N` only when the default is clearly too low or too high.

## A good example

> **Title:** Add a stalled-count line to the overview documentation
>
> Document the `stalled` field of `/api/overview` in `docs/overview.md`, with
> one example response.
>
> Acceptance criteria:
> - Only `docs/overview.md` changes.
> - The example matches the field names in `runtime/overview.py`.
> - Existing tests pass.
>
> Budget: $2

Why it works: one change, one agent-writable file, a checkable result and a
small budget.

## A bad example

> **Title:** Add agent cohorts to the API and show them on the dashboard
>
> Add cohort counts to `runtime/__main__.py`, update `runtime/budget.py` and
> change `.github/workflows/ci.yml` to run the new checks.

Why it fails: it needs three safeguards (`runtime/__main__.py`,
`runtime/budget.py` and `.github/`), so no agent can finish it. It also bundles
several changes and has no acceptance criteria. Either a human makes the
protected changes first, or the issue is split so that each agent task touches
only writable files.

## Checklist

- [ ] Labelled `agent-task` and `ready` only after the writable-file check.
- [ ] One small change, with acceptance criteria that can be tested.
- [ ] Any `depends on #N` and `Budget: $N` lines are on their own lines.
- [ ] No hold label left on by mistake.
