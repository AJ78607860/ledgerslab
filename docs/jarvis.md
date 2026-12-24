# Quadrahelm command centre

Quadrahelm (internal name, pending naming clearance) is the human interface to the
Ledger’s Lab workforce. It replaces the Control Tower’s front page and keeps the
existing Tower, ledger and Control Centre underneath it. It serves the human
oversight principles of the [Founding Bible](AGENTIC_PLATFORM_VISION.md):
evidence before claims, independent verification and human authority over
consequential actions.

## What it shows, and where each fact comes from

| On screen | Source | Live? |
|---|---|---|
| Agents, their function, current task, outcomes | Signed `ll-pilot-v1` journal comments the runtime writes on each task issue | Every 20 s with a token, 75 s without |
| Run activity (“run active”) | GitHub Actions jobs named `work (N)` | Same |
| Tasks, dependencies, pull requests, blockers | Existing Tower snapshot (issues, PRs, checks, reviews) | Same |
| Rejections and reviewer findings | `rejected` journal records, including the signed `findings` field | Same |
| Models | Runtime ledger when a run has sent it; otherwise the configured model, labelled “configured” | When ingested |
| Spend and tokens | Runtime ledger (Control Centre) | When ingested |
| Event stream and Time Machine | Quadrahelm event log: one row per observed event, deduplicated by a stable id | Server-sent events |

Unknown values stay unknown. An agent exists on the map only because a journal
record or ledger row names it; an animation plays only because an event was
recorded. Replays are marked HISTORICAL REPLAY.

**The Time Machine's map (December 2026).** A replay plays on its own dark
"Neon grid" stage in either theme, with an arc on the outer ring showing how
far it has run. It draws the workforce as an
orbit: Quadrahelm's square core in the middle, each agent as an orb in its
company's colour on an inner ring, and the tasks it touched on an outer ring
with their labels pointing outwards. An agent's hoops turn slowly at rest and
fast, with a brighter glow, while the record shows it working; each thread
takes its agent's colour. The map frames itself and keeps doing so when the
panel changes size (entering and leaving full screen), until you pan or zoom;
**Fit** hands the camera back. Labels never sit on top of each other; a small
panel shows task numbers only, and full screen shows titles. The timeline
keeps step with the replay (the latest event is marked and kept in view, and
each day is named once). In full screen the replay has its own Play button
and timeline, a clock, one panel per agent (the stage it has open at that
moment, how its recorded events fall across the window, its last three events
and its passed, rejected and failed stages so far) and four counts (agents
with a stage open, tasks with a stage open, stages passed so far, rejected so
far), all taken from the same recorded events. Reduced motion turns the movement
off.

What the replay does and does not claim:

- **It is read-only.** Nothing in the Time Machine opens a record or sends a
  command. Dragging a recorded task onto an agent does nothing there; on the
  live map the same gesture still asks Quadrahelm to assign the task.
- **A stage is open from its recorded start to the same agent's next recorded
  outcome on that task** (passed, rejected, failed or released). An agent with
  two tasks started and one finished still has a stage open. If the record
  holds no outcome, the stage stays open: the replay does not guess that it
  ended. "Open" is what the record holds, not proof that work is going on, and
  the counts are worded that way.
- **An open stage the record has moved past is "unconfirmed".** Once another
  agent has a later event on the same task, the earlier start still counts as
  open, but its agent is no longer drawn as working and its panel says "no
  outcome recorded".
- **Hand-off lines** follow each task's own order of events, one line per pair
  of agents whichever way the work went.
- **The bars in an agent's panel count recorded events**, not time worked.
- **Task titles are today's.** The record holds task numbers only, and the
  tooltip says so.
- **The clock is the replay position**, not the time of the last recorded
  event.
- **Unknown is shown as a dash.** Until the history has loaded, and if it
  cannot be loaded, the counts show "–", the map is empty and the HISTORICAL
  REPLAY marker stays up. A window that is still loading, or that fails,
  leaves nothing from the previous window on screen, and an answer that
  arrives after you leave the page is dropped.
- **A window returns at most 2,000 events, the earliest first.** When a
  window is cut, the timeline says so, and the replay stops at the last event
  it has instead of running on to now with incomplete totals. Choose a
  shorter window to see the rest. If a project is selected and none of the
  returned events belong to it, the page says its history in that window is
  not known and shows dashes, because its events may lie in the part that was
  not returned; it does not say "no events". Events that belong to no
  project (an operator's audit entry) are shown with every project, but they
  do not count as that project's own history.
- **When one ring cannot hold every task's label**, tasks show their number
  only and take turns on several rings, so no two labels touch. The orbit is
  always shown whole, however small the panel, and it never hides its own
  numbers as it zooms out. Leaving the replay gives the live map its titles
  back.
- **The room kept round the map follows the panel**, also while the replay
  is paused. Room for the two agent panels is kept only while they are
  actually on screen, which the page reads from the panels themselves: on a
  laptop the page is scaled to fit, and a measured width would then disagree
  with the style sheet that shows or hides them.
- **Zooming out never zooms in.** Fit and your own zoom share the orbit's
  floor, so a map that Fit has drawn very small stays that small when you
  press minus or scroll out. The live map keeps its own limits.
- **A fit that is about to happen yields to you.** Entering full screen and
  changing the view fit the map a moment later; if you pan or zoom first,
  that fit is dropped. On the live
  map, labels are kept clear of each other up to 300 nodes; beyond that it
  relies on thinning labels as it zooms out.
- **A project collapsed on the live map** hides nothing in the replay.

## Pages

Every page has its own address, so links, bookmarks and the browser’s back
button work. Filters and searches are kept in the address (for example
`#/tasks?f=blocked&q=ledger`).

| Address | What it holds |
|---|---|
| `#/` | Dashboard. Each number links to the filtered records it counts |
| `#/needs-you` | Decisions (tasks labelled `needs-human` or awaiting approval), warnings, security concerns and informational signals, kept apart. Decisions show the reason, the agent’s recommendation, issue and PR links, and the actions you are allowed to take |
| | A task that is only parked (labelled `hold`, never started, with no record, pull request, running job, local attempt or unmet dependency) is backlog, not an alert: it is left out of the Needs you count and of the assistant's "what needs me?" answer, and listed under Up next as "On hold", after the work that can start. This needs proof that nothing has happened: if the task's journal could not be read, or the task is beyond the newest 25 the dashboard reads journals for and was not read before in its current version, it still counts as needing you. History already read is kept while the issue is unchanged. Up next shows the first six rows and says how many more are in All work |
| `#/agents`, `#/agents/<peer>` | The workforce and each agent’s profile: assignment, model and provider, tests, budget, blockers and retries, recent activity |
| `#/tasks`, `#/tasks/<n>` | Searchable tasks with filters; each task’s facts, blockers, PRs and journal |
| `#/prs`, `#/runs`, `#/journal`, `#/ledger` | Evidence records |
| `#/map`, `#/replay`, `#/performance` | Live map, Time Machine and outcomes |
| `#/controls`, `#/missions`, `#/memory`, `#/settings` | Control Centre switches and audit trail, missions, collective memory, data sources and preferences |
| `#/command` | The full conversation with Quadrahelm |

**Actions on a decision.** *Check before clearing hold* first checks the signed
journal for remaining allowance and, if a review stage stalled, an independent
replacement. Only then does it offer to remove the `needs-human` label
(Quadrahelm may remove it but never add it). Clearing the hold does not
guarantee that a worker starts. *Reject: keep it
on hold* asks for a pause. *Reply* posts your answer as a comment the runtime
reads on its next wake. Each is proposed first and runs only after you press
Confirm, and only when `LEDGERSLAB_JARVIS_TOKEN` is set. Pausing an agent stays
in the Control Centre.

**Suggested tasks.** The *Proposed* tab on `#/needs-you` lists follow-up
tasks the Control Tower suggests (the `proposals` field of `/api/overview`,
issue #94), each with its evidence. *Approve: create the task* opens an issue
on Ledger's Lab labelled `agent-task` and `ready` with `Budget: $10`, after you
confirm; *Dismiss* hides the suggestion. Both are recorded in the event log,
and an approved or dismissed suggestion is not offered again. The same works
by command: `approve proposal <kind> <owner/repo#N>` or `dismiss proposal …`.
Nothing is created or spent without your confirmation.

## Deploying an agent

The Deploy page shows agents as coloured balls and open agent tasks as cards.
Drag or tap an agent onto a task, or accept Quadrahelm’s suggestion.
Quadrahelm asks you to confirm before adding an `agent:<vendor>` label for a build
or a `reviewer:<vendor>` label for a review. The label sets a preference for
the first build only. No model reviews its own work.
Only issues with both the `agent-task` and `ready` labels are picked up.

## Talking to it

- **The orb** (and the microphone button) asks one question by voice: Quadrahelm listens, answers on screen and aloud, and stops. Press either while Quadrahelm is talking to cut it short and ask again.
- **Hands-free** is a switch in the Quadrahelm panel: with it on, Quadrahelm listens again after each answer, until you switch it off, say “stop” or “goodbye”, or say nothing.
- One controller owns the microphone, the wake word and Quadrahelm's voice, so they never fight; the wake word pauses while you talk. Quadrahelm's own voice is kept out of the microphone (echo cancellation, and its audio is never routed into the microphone's level meter), and a turn ends when you stop talking, measured against the room's own noise level.
- If the language model is configured but a call to it fails, or it answers with nothing usable, the reply says so first, in fixed words (for example "HTTP 401: it rejected my key"), and then answers from the built-in commands. The provider's own message is never repeated, and no second model call is made. A dropped file is the exception: only the model reads files, so the reply gives the reason and stops, with no built-in answer.
- The spend meter's "AI answers today" adds up only the costs that were reported. An answer with no reported cost, or a call that failed after it was sent, is shown as cost unknown, never as $0. A request that was never sent (no key on the host, or a connection that never opened) is not counted.
- The conversation stays in the Quadrahelm panel on the right; replies never pop up and vanish. Hide the panel with its ⇥ button.
- **Deploy (the live map):** drag or tap an agent onto a task or pull request to send it there. Quadrahelm asks you to confirm, then adds an `agent:<vendor>` (build and fix) or `reviewer:<vendor>` (review) label, replacing any earlier choice for that role. The writer may add or remove only these eight labels (`agent:` and `reviewer:` with `anthropic`, `openai`, `google` or `xai`). The runtime treats it as an order preference only, and only for the first build: a fix round, a failover or a recruited builder is never redirected, and a vendor already involved in the change is still excluded, so no model reviews its own work, and the red team is never chosen by hand. Ledger's Lab tasks only, and only when writes are configured.
- **The background** shows real work: a pulse of light for each run or stage that starts (teal), each review result (violet) and each merge (green, with a ring). The pulses are decoration; Live activity on Home is the record you can open. After five minutes with nothing happening, the grid dims. All motion stops when your device asks for reduced motion.
- **The microphone** asks one question by voice.
- **Send** (or Enter) sends what you typed. **Open** shows the whole conversation.
- Any failure (blocked microphone permission, no microphone, speech service unreachable, nothing heard, the server not answering) is shown in the conversation.

### Voice details


Type, press the microphone, or switch on the wake word (off by default; it uses
the browser’s speech recognition and asks first). Replies are spoken in a
British voice: ElevenLabs when `ELEVENLABS_API_KEY` is set, otherwise the
browser’s own voice. Pressing the microphone while Quadrahelm speaks interrupts it.

Questions it answers from live data: “What’s happening with Caliber?”, “Why is
#34 blocked?”, “What is this?” (the selected node), “Show me what the agents
completed overnight”, “Compare the performance of these models”, “Brief me”,
“Show me the dependency graph”, “Ask the OpenAI peer for a progress report”,
“Show me the associated pull request”.

Actions (administrator only, each confirmed, each reported only after GitHub or
the control store reads back the change):

| Say | What really happens |
|---|---|
| “Create a task: …” / “Investigate …” | Opens an issue on Ledger’s Lab labelled `agent-task` and `ready`; the autonomous queue assigns builder, challenger and verifier from three vendors |
| “Pause this” / “Resume #34” | Adds or removes `hold` |
| “Prioritise #34” / “Lower its priority” | Adds or removes `priority` |
| “Emergency stop” | Turns on the master kill switch in the Control Centre. Resuming needs the Control Centre and the word RESUME; voice cannot resume |

“Mark #N ready” proposes adding the `ready` label to an existing task; the task's `Budget:` line still decides what it may spend. With the brain on, you can phrase any of these in your own words.

Things it will tell you it cannot do yet, rather than pretend: pin a task to a
particular agent (the runtime rotates vendors so nobody reviews their own work),
change workforce size (the `parallel` value in the `LEDGERSLAB` repository
variable), or act on Caliber or Arena.

## Missions on connected repositories

The **Missions** section, and the voice command “Plan a mission on
owner/repo: clear the pull request backlog, then build the next feature”, use
the multi-tenant onboarding code (`runtime/tenancy.py`, `runtime/onboarding.py`,
`runtime/missions.py`):

- **Connections** lists the GitHub App installations recorded on this host and
  the repositories each customer chose. *Refresh connections* re-reads them
  from GitHub. *Connect a repository on GitHub* opens the App’s install page;
  installing and choosing repositories happens on GitHub, never in Quadrahelm.
- **New mission** reads the chosen repository through a read-only installation
  token, builds its profile and backlog, and stores a bounded plan in that
  customer’s private mission store. The plan shows the tasks, their order,
  questions that block writes, and the merge policy.
- A plan does nothing by itself. *Go* (or *Start* on a suggestion) sends a
  signed approval to the mission runner, which builds the chosen tasks through
  the reviewed execution path; Quadrahelm never writes to a customer repository
  itself (`CredentialBroker.writer` stays closed). On a host without the
  runner, Go and Start say so and nothing runs.
- **Connect GitHub** (Projects → *Connect GitHub* or *Connect more*) lists every
  repository each installation shared with the App on GitHub, with GitHub's own
  language and last push. Tick the ones the agents may work on and set the
  branch for pull requests (never `staging`) and an optional test command;
  *Connect* switches those projects on. Unticking a connected one switches it
  off and stops its missions, as *Remove from agents* does. Repositories are
  added to or removed from the App on GitHub's own page, never in Quadrahelm.
- **Projects** shows the connected repositories (state, tasks, AI work this
  week, settings) and **Quadrahelm suggests starting with**: the plan a mission
  would make, read from GitHub when you open it and not stored. No model runs
  for a suggestion. *Start* plans it again, checks it still holds the tasks you
  ticked, and approves them like *Go*; it needs a weekly budget and the mission
  runner, and says which is missing.
- The emergency stop also stops every planned or active mission.
- Repository names and plans are shown only to the signed-in administrator;
  the shared event stream records counts only.

## Configuration (host environment)

| Name | Kind | Purpose |
|---|---|---|
| `LEDGERSLAB_TOWER_TOKEN` | secret | Fine-grained token, **read** access to Issues, Pull requests, Checks and **Actions** on the configured repositories. Without it Quadrahelm falls back to anonymous reads of public repositories, which GitHub rate-limits per IP |
| `LEDGERSLAB_JARVIS_TOKEN` | secret | Fine-grained token, Issues **read and write** on Ledger’s Lab only. Enables task creation and labels. Falls back to `LEDGERSLAB_CONTROL_PUBLISH_TOKEN` |
| `ELEVENLABS_API_KEY` | secret | ElevenLabs key restricted to Text to Speech and Speech to Text |
| `JARVIS_VOICE_ID`, `JARVIS_VOICE_TTS_MODEL`, `JARVIS_VOICE_STT_MODEL`, `JARVIS_VOICE_DAILY_LIMIT` | setting | Optional; default voice is George, a British voice |
| `LEDGERSLAB_PILOT_HANDOVER_KEY` | secret | Optional for reading: journal signatures are then verified and shown as such. **Required**, with `LEDGERSLAB_PILOT_BOT_LOGIN`, for the dashboard's clear-`needs-human` button, which checks the signed journal before clearing |
| `LEDGERSLAB_PILOT_BOT_LOGIN`, `LEDGERSLAB_PILOT_TRUSTED_AUTHOR_IDS` | setting | Collective memory. With the handover key, Quadrahelm shows signed lessons from issues labelled `ll-memory`; a lesson counts as validated only after a 👍 from a trusted id. Without them the Memory page says what is missing |
| `AJ_LLM_LAYER_URL`, `AJ_LLM_LAYER_KEY` | setting, secret | Optional, and preferred. Quadrahelm's brain runs on AJ's own LLM Layer ([AJ-LLM-Layer](https://github.com/AJ78607860/AJ-LLM-Layer), `POST /v1/complete`): the Layer holds the provider keys and picks the model. The key is this app's own Layer key, from the Layer's `AJ_LLM_GATEWAY_KEYS` (for example `quadrahelm:<key>`). Calls are sent as `personal` data, so only providers the Layer approves for personal data see them. The same spend controls apply: a reservation assumes six billed attempts on the Layer’s dearest model, the most its router can bill for one request, and the cost the Layer reports is recorded (an implausible one, such as $0 for a call that used tokens, is replaced by the tokens priced at that ceiling). The key is never sent on after a redirect. If the control registry refuses unlisted models, register `ajllm/standard`. A malformed address switches the brain off rather than falling back to OpenRouter |
| `JARVIS_LLM_LAYER_TIER` | setting | `fast`, `standard` (default) or `smart`: the tier asked of the Layer, which may still escalate |
| `JARVIS_OPENROUTER_KEY`, `JARVIS_MODEL` | secret, setting | Optional, used only when the Layer is not configured, and a separate key from the agents' own OpenRouter setup. With it, every message goes to Quadrahelm's brain (`runtime/jarvis_brain.py`): the model reads through read-only tools (the live state, a task, an issue, pull request, comments or checks on the Ledger’s Lab repository (never a client's, such as Caliber), the time, and the weather from Open-Meteo, which needs no key), answers any question, and may act only by proposing one of the commands above, which you confirm. Without it, only the built-in commands work. Every call goes through the shared spend controls: it needs `LEDGERSLAB_PAID_CALLS=enabled`, stops on `LEDGERSLAB_STOP` and the Control Centre’s kill switches, must pass the model registry and budgets, and is recorded in the ledger as agent `jarvis-assistant`. A refused call never reaches OpenRouter |
| `JARVIS_MODEL_CHEAP` | setting | Optional. Without the brain, a cheaper OpenRouter model tried first for free-form questions (the brain uses `JARVIS_MODEL`); `JARVIS_MODEL` is called only when it says it doesn't know. Same spend controls. The bar's spend meter shows today's answers, their cost and how many the cheap model handled |
| `JARVIS_OPERATOR_NAME` | setting | Name used in briefings |
| `LEDGERSLAB_JARVIS_DB` | setting | Event history file; defaults next to the ledger. On a host without a persistent disk history restarts empty and refills from GitHub |
| `LEDGERSLAB_APP_ID`, `LEDGERSLAB_APP_PRIVATE_KEY` | setting, secret | The Ledger’s Lab GitHub App, for Missions. Without them the Missions section says the App is not configured |
| `LEDGERSLAB_APP_SLUG` | setting | Optional. The App’s URL name, for the *Connect a repository* link |
| `LEDGERSLAB_TENANT_ROOT` | setting | Where connections and missions are stored (default `.ledgerslab`). On Render’s free plan use `/tmp/tenants`; it is lost on redeploy |
| `JARVIS_MISSIONS=off` | setting | Hide Missions |
| `Quadrahelm=off` | setting | Serve the classic Tower instead |

The classic tables remain at `/tower`; the Control Centre stays at `/admin`.

## Limitations (Phase 1)

- Missions are planned, not run, on connected repositories. Memory, simulation
  and research missions are not built; the “Next” section says so.
- On Render’s free plan the event history lives in `/tmp` and is lost on
  redeploy. Journal, job and merge events are re-read from GitHub, so the map
  and recent history recover; older audit rows do not.
- Control Centre changes reach hosted runners only when the control issue,
  signing key and publish token are configured; Quadrahelm shows that status in the
  **Controls** source pill and in the kill-switch confirmation.
- The Runs page reads the 20 most recent workflow runs, and job detail only for
  runs active or finished in the last three hours. The full history links to
  GitHub Actions.
- Spend and per-agent budget show as unknown until the runtime ledger is
  ingested.
- Security concerns are found by matching words in blockers and findings; they
  are not the output of a security scan.
- The Pull requests page lists PRs linked to tasks, not every PR in the
  repository.


## The command bar

- **Suggestions as you type.** Common commands, plus `why is #N …?`, `let #N continue` and pending proposals, drawn from the live state.
- **Files.** Drop a text file (log, CSV, Markdown, code; up to 512 KB, the first 8,000 characters are read) on the bar, or use 📎. Files go only to the read-only assistant and skip the command parser, so a file's text can never trigger an action. Images and PDFs are not supported yet.
- **Live words.** With your browser's speech recognition, the words appear as you speak, and Quadrahelm acts only on the final transcript.
- **Voice costs.** Quadrahelm speaks only when spoken to, unless *Read every reply aloud* is on. Repeated phrases are replayed from a cache of up to 200 recent clips at no cost. The spend meter under the bar shows today's ElevenLabs clips, billed characters and free replays.
