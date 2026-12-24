# The agent definition

What Ledger's Lab's engineering agents are told and how they are run, as data
with one version tag. The runtime loads it with
[`runtime/agent_definition.py`](../runtime/agent_definition.py).

| File | What it holds |
|---|---|
| `manifest.json` | The version tag, such as `agents-v1` |
| `prompts/*.md` | Each role's instructions, the engineering rules, the reply format and the peer review prompt |
| `prompts/replies.json` | What the runtime says back: unreadable replies, steps remaining |
| `prompts/briefs.json` | Sentences added to a task's brief: revisions, resumed work, earlier failures |
| `tools.json` | The actions, and which of them each role is offered |
| `routing.json` | The builder router's settings |
| `harness.json` | Step and reply limits, context trimming, retries |
| `policy/` | **Protected.** `caps.json`: the range every setting must stay in. |

**To change it:** edit the files and give `manifest.json` a new version tag. A
tagged version never changes. The evaluator that scores a change is a separate
step of the [RSI Bible](../docs/quadrahelm-rsi-bible.md).

Autonomous agents cannot write here (RSI-1). The loader refuses unknown files
and settings, a tool a role may not have, and any number outside `policy/`,
which is always read from the running checkout, never from the proposed version.
