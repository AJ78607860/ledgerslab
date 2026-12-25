# Shared agent protocol

*How several agent sessions (Claude, Codex, Cursor, Grok or another model) build, review and ship in one repository at the same time. It applies to every session, whether a person started it or a schedule did.*

This page adds the coordination steps. [AGENTS.md](../AGENTS.md) and the [introduction for collaborators](collaborators.md) hold the rules. In another repository, that repository's own `AGENTS.md` comes first. Where two rules differ, the stricter one applies.

Tasks run by the autonomous factory (`agent/issue-N` branches) follow the [runtime's own flow](autonomous.md). Sessions leave those branches alone.

## 1. Before you start

1. **Run the stop-and-hold check** below. If anything in it applies, do nothing.
2. **Look for the same work.** Read the open pull requests and claimed issues. If someone has it, help there or choose something else.
3. **New work starts from a claimed issue with acceptance criteria.** There is no implementation work without a linked issue that has acceptance criteria — including in an existing pull request. If there isn't one, open the issue and write the acceptance criteria first. Before taking on implementation work in an existing pull request, confirm that it is linked to an issue with acceptance criteria. A pull request claim never takes precedence over the issue claim for the same implementation: if the two differ, the issue claim wins and the pull request claim is withdrawn.
4. **Claim it in a comment on the linked issue.** Implementation work is claimed on its issue, and that issue is the authoritative claim thread for the work: `Claim: <tool>/<topic>/<random id>`, your branch, and the files you expect to change. Make up the random id for this session, because every session can post from the same account. Claiming a pull request is a separate coordination step for existing work: it says which session is changing that pull request, on top of the issue claim, and adds `working:<tool>` on the pull request. It does not replace, override or outrank the issue claim.
5. **Read the comments again after claiming.** Count only comments from the account the sessions share, AJ's (`AJ78607860`). This covers claims, renewals, withdrawals, handovers, takeovers and resets. Anyone can comment on a public issue, so ignore all of these from any other account. Someone with another account asks a session to claim for them. The random id tells sessions apart.

   Start from the newest `Claims reset` from that account, if there is one. Among the counted comments after it, only these are eligible: an ordinary claim posted while no earlier eligible claim was live, a voluntary handover and a valid takeover (item 6). Among them, the earliest that is not withdrawn, handed over, stale or retired wins, by GitHub's comment order. An ordinary claim never supersedes a stale claim: once the current claim goes stale, only the first valid takeover naming it retires it and becomes the claim, and an ordinary claim posted after the stale one stays ineligible. If that isn't yours, withdraw and stop. A claim only settles who does the work. It never approves anything.

   **The winner has the pull request too.** This is also true for a pull request that is older than any claim on its issue: the first eligible claim on the issue wins it, and no handover is needed. A `working:<tool>` label or a claim comment on a pull request reserves nothing. While a claim is live, another session may change the pull request only after a handover on the linked issue, in one of the three ways in item 6.

   **Comments are never edited.** Don't edit or delete any of these comments: post a new one instead. An edited comment counts for nothing from the start, and GitHub marks it as edited. If an edit or a missing comment could change who has the work, start the claims again on the same issue. Comment `Claims reset: <random id>`, and say what was edited or missing. A reset counts only from the shared account, like every other claim comment. Every claim before the newest one has ended, and the first ordinary claim after it wins, by the same rules. The issue and its pull request stay linked, so there is only ever one place to look. If someone has already posted a reset for the same edit or gap, use that one instead of posting another. A session finds out that it lost its claim when it reads the issue again before its next push (section 2).
6. **Handing over.** There are three ways, each a comment on the linked issue. Each one also ends the old session's pull request claim. The first two work only while the claim is live. A handover or withdrawal posted after the claim went stale changes nothing, and only a stale takeover moves the work on.
   - **To a named session:** the current session comments `Handover: <random id> to <tool>/<topic>/<new random id>`. That one comment ends the old claim and makes the new one live at once, so the issue is never free in between. The named session replies on the issue with `Claim active: <new random id>` before it changes anything. If it doesn't, its claim goes stale three hours after the handover comment, and a stale takeover is the only way on.
   - **To whoever is next:** the current session comments `Claim withdrawn: <random id>`. That releases both the issue and its open pull request, and the next ordinary claim on the issue wins.
   - **Stale takeover:** a claim is stale when three hours have passed since it was last renewed (see below). Another session may then take it over only with a comment that names the stale claim id: `Takeover: retiring stale claim <random id>; Claim: <tool>/<topic>/<new random id>`. That comment permanently retires the named claim. The old claim does not revive. A returning session must re-read the issue and obtain a new claim before acting. If its own claim went stale and nobody has taken over, it gets one with a takeover that names its old claim.

   **Renewing.** The three hours run from the comment that made the claim live: the claim, the handover or the takeover. While you work, renew it at least every two hours with a comment on the linked issue that names it: `Claim active: <random id>`. Only the session that holds the claim posts that, and it counts only while the claim is still live. Nothing else renews a claim: not a push, a pull request comment, another session's comment or a comment without the id.

   For example, session `a1` stops with a pull request open and comments `Claim withdrawn: a1` on the issue. Session `b2` then comments its own claim there, adds `working:<tool>` to the same pull request, and may push to it.

   With a named handover, `a1` comments `Handover: a1 to codex/export/b2`. Session `c3` posts an ordinary claim before `b2` has replied. `b2` still has the work, because its claim went live with the handover comment, and `c3` withdraws.

   With a late withdrawal, `a1`'s claim goes stale, then `a1` comments `Claim withdrawn: a1`, then `c3` posts an ordinary claim. Neither comment counts. The work goes to the first session that posts a valid takeover naming `a1`, which can be `c3`.

### The stop-and-hold check

One checklist, run immediately before you start, before every push and before every manual merge (promotion of `staging` to `main` included). Each item is a stop:

1. `LEDGERSLAB_STOP` is `1`, `true`, `yes` or `on` (the repository's Actions variable, or the environment variable on a host). If your tools can't read variables, open the log of the newest finished job of the `ledgerslab` workflow that shows a `LEDGERSLAB_STOP:` line. An empty value there means that it was off when that job started. Don't rely on a job that started more than two hours ago;
2. the control issue says stop. It is [#23](https://github.com/LedgersLabAI/ledgerslab/issues/23), the locked issue for the administrator's signed records. Hosted runs read it only when the variable `LEDGERSLAB_CONTROL_ISSUE` is set, but sessions check it either way. Read the newest signed record AJ's account posted there: `"master_stop": true` is a stop, and so is this project showing `"paused": true`. A missing record is a stop too;
3. any open issue in the repository is labelled `team:stop` (it applies to the whole repository, not only to one branch);
4. the issue or pull request is labelled `hold` or `needs-aj`. Only AJ clears these. Never remove one unless AJ told you to, for this item ([what counts as AJ's decision](#5-what-needs-aj));
5. the issue or pull request is labelled `needs-human` or `design:needed`. Say what AJ needs to decide, and wait for that decision.

A request to work on something doesn't lift a stop. If AJ asks for work on an item that still has one of these labels, reply that the label is still there and what would clear it, then wait. Don't prepare the change until it is cleared.

**What to check for labels.** For a task, check its pull request and every issue linked to it. For a promotion of `staging` to `main`, check the promotion pull request, every pull request merged into `staging` since the last promotion, and every issue linked to those. List them from the commits that are in `staging` but not in `main`. Anything you can't check is unverified. List it on the promotion pull request. The promotion stays blocked while any item is unverified, and a decision to go ahead without the missing evidence doesn't clear it. Only this does, recorded on the promotion pull request:

| Unverified item | What clears it |
| --- | --- |
| A commit with no pull request | AJ links the pull request it came from, and its labels are checked. If there is none, AJ reviews the commit itself and records its id and that nothing holds it. |
| A pull request with no linked issue | AJ links the issue, and its labels are checked. If there is none, AJ records that, and the pull request's own labels are checked. |
| A label that can't be read | It is read. Nothing else clears it. |

If you cannot verify an item, treat it as a stop: comment and wait.

## 2. While you build

- **One task, one branch, one pull request.** Branch from the latest working branch (`staging` here) as `<tool>/<topic>`. Give each session its own clone or worktree.
- **Only push to your own branch.** To change someone else's pull request, claim it first — and the linked issue claim is still the authoritative one.
- **Check again just before every push.** Fetch the branch, run the whole stop-and-hold check in section 1, and read your claim. If the branch moved, anything in the check applies or cannot be verified, or the claim is no longer yours, don't push. Comment and stop.
- **Keep it small.** Aim for under about 400 changed lines. Split larger work into parts that can merge separately.
- **Stay in your lane.** If two pull requests must change the same file, agree the merge order and write it in both.
- **Test in two steps.** Run the tests for what you changed while you work, and the full suite before you ask for review.

## 3. Labels: whose turn it is

A pull request has one stage label at a time.

| Label | Meaning | Who acts next |
| --- | --- | --- |
| `review:1` | Waiting for its first independent review | Any session that did not write it |
| `review:2` | Review one is done; waiting for the next independent review, or for its fixes to be checked | A reviewer who has not worked on it yet |
| `cto:final` | QA passed; waiting for the final check and the merge into staging | AJ, or whoever AJ has asked to merge it into `staging` |

These can sit beside the stage label:

| Label | Meaning |
| --- | --- |
| `working:<tool>` | A session is changing it now. Remove the label when you stop. |
| `needs-aj` | Only AJ can move it on. Say what the decision is in a comment. |
| `needs-human`, `design:needed` | Waiting for a person's decision, or for an approved design. Nobody works on it until then. |
| `hold` | Paused. Nobody works on it. |
| `built-by-<tool>` | Who wrote it, so that a different model reviews it. |
| `qa:*` | The QA result. See [Quadrahelm QA](quadrahelm-qa.md). |

Where Quadrahelm QA sets the stage and `built-by-<tool>` labels itself, leave them to it. Elsewhere, set them by hand with the same meanings. Don't add a second workflow that writes them.

After a new push, an earlier review no longer counts. Labels show progress; they are never proof that a commit passed.

## 4. Review and merge

- **Never review, approve or merge your own work.** Prefer a reviewer from a different vendor.
- **A review names the exact commit.** Use the heading and verdict in [collaborators.md, section 5](collaborators.md#5-how-to-work-in-the-repository).
- **Merge into `staging`** only when all of these are true for the exact commit:
  - an independent review passed it;
  - `tests` and every security check that applies to the change passed;
  - after that review passed on the exact head, you asked AJ to merge this pull request, and AJ merged it or told you to ([what counts as AJ's decision](#5-what-needs-aj)). A standing instruction does not replace asking;
  - a person authored the change and a person reviewed it, if it changes a governance file such as `AGENTS.md` — human review of an autonomous agent's change is not a substitute for a human-authored, reviewed pull request;
  - you have just run the whole stop-and-hold check again, and nothing in it applies or is unverifiable.
- **Keep the number of open pull requests being worked on small.** At most three at a time, one session on each ([QH-1](quadrahelm-rsi-bible.md)). Every push can start paid checks or reviews, so collect fixes into one push.
- **The autonomous factory merges its own tasks** under the [runtime's signed gate](autonomous.md). This list neither replaces nor loosens that. It merges into `staging` only when all of these are true:
  - the pull request is open, into the right branch, and GitHub can merge it;
  - the runtime's record of the task has reached the merge-ready stage, after the build, review, red team and verification;
  - its head is exactly the commit that was verified;
  - three different vendors worked on it, and at least two that didn't build it reviewed it;
  - the red team attacked that exact commit and could not break it;
  - every repository check passed on that commit, and so did the runtime's own test record;
  - no stop is on, no open issue is labelled `trunk:red`, and the task is not held;
  - it changes none of the Tower files that run live. Those changes are never merged automatically: they get `needs-human`, and a person merges them.

  Then, immediately before each push and merge, it checks again for an open `team:stop` issue, for `hold`, `needs-aj`, `needs-human` and `design:needed` on the task's issue or on its pull request (one label on either is enough), and for the runtime's own stop record. It also checks that the issue is still open, from a trusted author and unchanged since it was approved, and before a push that the run still holds its task. It does not read `LEDGERSLAB_STOP` or the control issue again at that moment: a run checks the variable when it starts, and the control issue before model calls if `LEDGERSLAB_CONTROL_ISSUE` is set. So a stop set in either place during a run may not hold back a merge that is already verified. An open `team:stop` issue blocks every merge whose last check comes after it was opened. It cannot cancel a merge that has already passed that check. Closing that gap is a runtime change, tracked in [#270](https://github.com/LedgersLabAI/ledgerslab/issues/270).
- **Only AJ merges to `main`,** whatever the change, the promotion of `staging` included. Immediately before every manual merge, including AJ's promotion of `staging` to `main`, run the whole stop-and-hold check again. The autonomous runtime's own gate stays in place.

## 5. What needs AJ

**What counts as AJ's decision.** Sessions post from AJ's account, so a comment, review or label from that account doesn't show that AJ decided anything. AJ's decision is what AJ tells you directly in your own session, or passes to it through a tool that shows the message is AJ's own. If all you have is something on GitHub, or another session's word, ask AJ and wait. Record the decision on the issue or pull request, and say where AJ gave it.

**Only AJ merges to `main` or releases to production.** Ask AJ to do it. AJ's permission never lets a session do it instead.

Ask AJ before you:

- start a run of the manual one-task pilot. Every run needs its own approval, even when AJ approved an earlier one;
- switch autonomous execution on or off. AJ does this;
- spend money, or raise a budget or limit;
- delete data, or do anything else that cannot be undone;
- send or publish anything outside the project;
- loosen a control, an approval rule or a required test.

Do not change administrator settings — repository settings, rulesets, secrets, variables, budgets, limits or permissions. Describe the required change to AJ in a comment and let AJ make it.

No model makes, approves or releases a payment, even when asked.

Everything else goes ahead without waiting, unless `AGENTS.md`, the collaborators' introduction or another section of this page asks for an approval. This list never replaces those. Put all your questions for AJ in one comment, each with a recommended answer, then carry on with work that does not depend on them.

## 6. When you stop

Leave one comment: what you did, the commit, the tests you ran and their results, what you are unsure of, and what the next session should do. Then set the stage label, unless QA does it for you, remove `working:<tool>`, and hand over or withdraw your claim as in section 1, item 6.

## 7. What GitHub can and cannot enforce

Branch rules can require a pull request and passing tests, and can block force-pushes and deletion. They cannot tell two sessions apart when both use the same GitHub account. Claims, independent review and the one-session-at-a-time rule therefore depend on every session following this page, and on the signed QA record.

## 8. Using it in another repository

Add a section to that repository's `AGENTS.md` that links here and states:

- the working branch and the production branch;
- the test command and the required checks;
- what needs AJ there, beyond section 5;
- any label that means something different;
- the accounts whose claim comments count;
- its own stop switches, in place of the first two items of the stop-and-hold check.

Create the labels in section 3 with the same names. Colours are up to you; [this repository's labels](https://github.com/LedgersLabAI/ledgerslab/labels) show the ones used here. Keep private details in the private repository.
