# Troubleshooting stopped tasks

This guide explains why an autonomous task can stop, as recorded in the signed journal on the issue and shown in JARVIS, and what a maintainer can do to resume it.

## Unreadable reply codes

When an agent reply cannot be parsed into a valid JSON tool action, the runtime counts the failure in `unreadable` in the run's `agent_events` (without recording the raw reply text) and asks the model for one shorter JSON object. Up to `MAX_FREE_RETRIES` (6) unreadable replies per agent run are retried without consuming a step; after that, each unreadable reply uses a step. Every model call is still charged to the task budget.

- **`empty`**: The model returned an empty or whitespace-only reply. Usually transient; if repeated across runs, check provider health or simplify the brief.
- **`no_json`**: The reply contained text but no `{...}` JSON object. The model responded in prose rather than using the tool protocol.
- **`unparsable`**: A JSON object was found, but parsing failed even after tolerating literal line breaks and stray backslashes in strings.
- **`unclosed`**: A JSON object opened with `{` was never closed with `}`, typically because the reply was cut off mid-output.
- **`no_action`**: A valid JSON object was parsed, but it lacked a string `"action"` field.
- **`truncated`**: The model provider reported that the response hit its output token limit before completing. The runtime instructs the model to use smaller writes.

## Refusal codes

When an agent sends a readable JSON action that the runtime rejects, it increments the corresponding count under `refused` in the signed journal (`passed`, `rejected`, or `failed` records) and in JARVIS:

- **`safeguard`**: The action violated a runtime safeguard (for example, attempting a forbidden operation or touching safeguard-protected logic).
- **`protected`**: The target path is protected or restricted (outside `AGENT_WRITABLE` in `runtime/workspace.py`, such as runtime code, workflows, tests outside allowed patterns, or instruction files).
- **`tests_failing`**: The agent tried to finish or submit a verdict while the test suite was failing (or without a passing test run after edits).
- **`no_changes`**: The agent tried to finish without having made any changes to the working tree.
- **`missing_field`**: A required field was omitted from the JSON action (`KeyError`).
- **`bad_value`**: A field had an invalid value or type (`ValueError` or `TypeError`), such as an unmatched `replace` string or an invalid path.
- **`unknown_action`**: The `"action"` name is not one of the actions allowed in the agent's current mode.
- **`other`**: Any other runtime exception raised while executing the action.

Repeated refusals usually mean the model is trying to edit protected files, struggling to make tests pass, or misusing a tool parameter. Inspect the journal and PR diff to see whether the task scope needs narrowing.

## Pause states and resuming a task

When no bounded automated recovery path remains, the runtime pauses the task rather than looping indefinitely:

- **`hold`**: A maintainer-applied hold label (or any non-runtime hold) on the issue. The runtime never removes a `hold` label or a `needs-human` label applied by a person.
- **`needs-human`**: Applied by the runtime when bounded recovery is exhausted, accompanied by the exact reason and a fixed pause class in a hidden marker (`builders-exhausted`, `reviews-exhausted`, `pr-mismatch`, `budget`, or `runtime-error`). For legacy pauses created before automated recovery existed, the runtime checks the signed journal once and removes its own `needs-human` label if a bounded failover or recruit path exists; otherwise the task remains paused.
- **`builders-exhausted`**: A `needs-human` pause class indicating that builders used all bounded attempts (3 attempts per vendor and up to `MAX_FAILOVERS` = 2 vendor failovers, or lacked the required 30% unspent weekly/task budget for failover).

### How to resume a paused task

1. Read the latest signed journal comment on the issue (or the task view in JARVIS) to identify the pause class, failure reasons, `unreadable` counts, and `refused` counts.
2. Address the underlying blocker: clarify ambiguous requirements, narrow a task that hits protected files or step limits, resolve any closed PR or `pr-mismatch`, or ensure sufficient task and weekly budget remain.
3. Remove the blocking label (`hold` or `needs-human`) on the GitHub issue and confirm the task still carries `agent-task` and `ready`. The autonomous queue will pick it up on the next cycle.
