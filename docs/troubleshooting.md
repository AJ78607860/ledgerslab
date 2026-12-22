# Troubleshooting stopped tasks

Start with the signed journal on the issue or the task journal and event feed in Quadrahelm. The `passed`, `rejected` and `failed` records report counts of unreadable replies (`unreadable`), refused actions (`refused`) and free retries, not the raw replies. A count explains what happened during an attempt; it does not by itself mean the task paused.

## Unreadable replies

The runtime looks for a JSON object even in prose or code fences. It asks for a fresh JSON object when it cannot read an action. The first six unreadable replies per agent run do not use a step; subsequent ones do. Every model call still counts towards the task budget.

| Code | Meaning and what to check |
| --- | --- |
| `empty` | The reply was empty or whitespace only. If it recurs, check whether the model provider is returning replies. |
| `no_json` | There was no opening `{` for a JSON object. Check whether the brief encourages prose rather than a tool action. |
| `unparsable` | A candidate object could not be decoded even with the parser's leniency for line breaks and stray backslashes. Simplify examples with heavy quoting or escaping. |
| `unclosed` | An opening `{` had no complete matching object. If it recurs on large edits, split the work into smaller changes. |
| `no_action` | An object decoded but did not supply a string `action` field. Check any examples of tool replies in the brief. |
| `truncated` | The reply was unreadable and the provider flagged it as truncated. Split large writes into smaller edits. |

## Refused actions

These codes describe readable actions that the runtime would not carry out. Check the journal and any PR diff before deciding whether to clarify the brief, fix a blocker or take the work on manually.

| Code | Meaning and what to do |
| --- | --- |
| `safeguard` | The error was classified as a safeguard violation. Bring the task within the safeguards rather than bypassing them. |
| `protected` | The error identified something as protected or restricted, such as a path the agent cannot edit. Narrow the task to allowed files or handle protected work manually. |
| `tests_failing` | Tests did not pass when the builder tried to finish or an agent tried to give a passing verdict. The runtime runs tests if they have not been run since the last edit. Diagnose the failures before asking for another attempt. |
| `no_changes` | The builder tried to finish with no working-tree changes. Confirm that a change is still needed and specify what should be different. |
| `missing_field` | The action raised a `KeyError`, normally because a required field was absent. Correct any incomplete action examples. |
| `bad_value` | The action raised a `ValueError` or `TypeError`. Check field values and types in any examples. |
| `unknown_action` | The action name was unknown or disallowed in the current mode. Check that any examples use actions available in that mode. |
| `other` | A handled action error did not match a more specific code. Check the stage outcome and available run diagnostics before retrying. |

## Pauses and resuming

- **`hold`** is a blocking label, not a failure code. The runtime does not remove it. Confirm why it was applied before removing it.
- **`needs-human`** is a blocking label. When the runtime applies it because bounded recovery cannot continue, the pause comment gives the reason and includes a fixed class in a hidden marker. The runtime never clears a person's `needs-human` label. For its own older pauses without that marker, the runtime checks the signed journal once: it removes its label and continues if a bounded failover or fresh start with a recruit is available; otherwise it leaves the task with a person.
- **`stage-stalled`** is a pause class, not a label: a reviewer, the red team or the final verifier reported one signed failure for empty or unreadable replies, or exhausted its attempts for other reasons, and it could not be handed on: no other vendor was still independent of the change, the stage had reached its reassignment limit (each stage can be handed on once per round), or the task's budget was spent. Nothing was rejected. If the pause says the task's budget was spent, raise it with a `Budget: $N` line and remove `needs-human`, and the stage is handed on. Otherwise removing `needs-human` alone does not restart it; close the PR to start afresh, or narrow the issue.
- **`builders-exhausted`** is a pause class, not a label: no builder could finish the build stage and no permitted builder recovery could continue. Each builder gets three attempts, with at most two vendor failovers per task. Failover needs an eligible replacement and at least 30% of the task budget still unspent and spendable that week. Read the failed build records and the pause reason to see what blocked progress.

For a manual restart, address the reason first: clarify or narrow the work, resolve any PR blocker (a PR closed by a maintainer still blocks the task), or check what budget remains. Removing a label does not reset signed attempts or spending. To raise a budget, change only the amount on the `Budget: $N` line: any other edit to the issue's title or body makes it a new task, with a new journal, and a task that already has a pull request then pauses as `pr-mismatch`. Once the task is ready to continue, remove the blocking label and check that the issue is open, still labelled `agent-task` and `ready`, and otherwise eligible. The queue can then select it again when dispatch is available.
