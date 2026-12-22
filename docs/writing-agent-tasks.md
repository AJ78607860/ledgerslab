# Writing agent tasks the agents can finish

Agents have a limited number of steps and may change only some files. A task
that is too big, or that needs a protected file, burns budget and fails. This
guide shows how to write issues the agents can finish. For how the queue works,
see [Autonomous execution](autonomous.md) and [Quadrahelm](jarvis.md).

## Labels and lines the runtime reads

| You write | What it does |
|---|---|
| label `agent-task` | Marks the issue as work for the agents. |
| label `ready` | Releases it to the queue. Both labels are needed. |
| label `priority` | Puts it ahead of other eligible issues; otherwise the oldest goes first. |
| label `hold` | Pauses it. `needs-aj`, `needs-human` and `design:needed` also keep it out of the queue. |
| `depends on #N` | The task waits until #N is closed as completed. |
| `Budget: $N` | A line on its own sets the task budget in dollars (capped at $1000). |
| label `size:small`, `size:medium` or `size:large` | Sets the budget ($5, $15 or $40) when there is no `Budget:` line. |
| label `agent:<vendor>` | A preference for who builds first. |
| label `reviewer:<vendor>` | A preference for who reviews. |

The vendor names the runtime accepts are `anthropic`, `openai`, `google`,
`xai`, `moonshotai`, `deepseek`, `qwen` and `mistralai` (`AGENT_LABELS` in
`runtime/jarvis.py`). Each label is an order preference, applied only where the
independence rules allow. There is no label that chooses the red team. Without
a `Budget:` line and without a `size:` label, the size is guessed from the
length of the issue and the number of listed items, so a long issue gets a
bigger budget (`task_size` in `runtime/workforce.py`).

## Which files agents may change

In this repository agents may write only these paths (`AGENT_WRITABLE` in
`runtime/workspace.py`):

- `runtime/tower_assets/<name>.css` and `runtime/tower_assets/<name>.png`, where
  `<name>` uses only letters, digits, `_`, `.` and `-` and does not start with
  `.` (so `.x.css` is refused)
- `tests/test_tower<rest>.py` and `tests/test_overview<rest>.py`, where `<rest>`
  uses only letters, digits and `_` (no `-`, `.` or spaces)
- `runtime/overview.py`
- `runtime/tower_assets/tower.js` and `runtime/tower_assets/index.html`
- Markdown documentation: a `.md` file in any directory, where every folder and
  the file name use only letters, digits, `_`, `.` and `-`, and no part starts
  with `.` (no hidden folders or files)

The names matter: `tests/test_tower_state.py` and `docs/user-guide.md` are
allowed, but `tests/test_tower-state.py` and `docs/User Guide.md` are refused
(`is_safeguard` in `runtime/workspace.py`). Name new files to fit before
labelling a task `ready`.

Three of those run in the Tower server or the signed-in `/tower` page, so a
person must approve any change to them before it is merged
(`HUMAN_REVIEWED`): `runtime/overview.py`, `runtime/tower_assets/tower.js` and
`runtime/tower_assets/index.html`.

Everything else is a safeguard that only humans change. That includes the rest
of `runtime/`, other tests, `.github/`, dotfiles, dependency lists and any new
file outside the list. Even though they are Markdown, `AGENTS.md`, `CLAUDE.md`,
`GEMINI.md`, `CONTRIBUTING.md` and `docs/AGENTIC_PLATFORM_VISION.md` are
safeguards too.

## Check before you label `ready`

From [the lesson on #55 and #59](lessons/2026-12-12-overview-cohorts-and-stalled.md):
before labelling an issue `ready`, check that its acceptance criteria can be met
by changing only agent-writable files. Run the existing tests in your head: will
the change break a test in a protected file, such as one that pins an exact set
of fields? If a protected file must change, a human changes it first, or the
issue says so and a person builds it. "All existing tests pass" is an
impossible criterion if the right change breaks a test the agent cannot edit.

## Keep it small

Each stage is one agent loop with a limited number of steps (`--max-steps` in
`runtime/__main__.py`). The autonomous `run` and `worker` commands give each
stage 40 by default and `run` refuses more; `agent` and `bench run` default to
30, `dispatch` and `qa` to 20. Write issues for a 40-step stage: a person can
pass a higher number to some commands, but the queue never does. Reading,
searching, editing and running the tests all use steps. So:

- One small, testable change per issue.
- Name the files to change and the tests to add or update.
- Say how to tell it is done: a command, a test or an exact line of output.
- Split larger work into issues and order them with `depends on #N`.

## A good example

> **Define "red team" in the glossary**
>
> In `docs/glossary.md`, add one entry for "Red team", using the description
> in `docs/autonomous.md`.
>
> Acceptance criteria:
> - Only `docs/glossary.md` changes.
> - The entry is in the same style as the others and links to `autonomous.md`.
> - Existing tests pass.
>
> Budget: $5

It is small, names one file the agents may write, and can be checked.

## A bad example

> **Make the watchdog alert sooner**
>
> Change the alert threshold in `runtime/watchdog.py`, update
> `tests/test_watchdog.py`, add a workflow in `.github/workflows/` to run it
> hourly, and make sure everything is faster and better.

This cannot be finished. `runtime/watchdog.py`, `tests/test_watchdog.py` and
`.github/` are all safeguards, so every correct attempt fails and the retries
spend the budget. "Faster and better" cannot be tested, and the work is three
changes in one issue. A person should make the protected changes, and the
remaining agent-writable part should be a separate, small issue.
