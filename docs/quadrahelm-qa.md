# Quadrahelm QA

Quadrahelm's own QA agent (#220). It independently reviews every open pull request into `staging`, whoever wrote it: an agent, a Claude or Codex session, or a person. If it finds a blocking problem, a fixer from a different model vendor fixes it, and the same independent reviewer checks the new version. This repeats until the review passes or three rounds are used up. A person still merges every pull request.

AJ, 21 Dec 2026: *"A state-of-the-art QA agent that reviews PRs and comments on them... it does the QA, then it fixes the PR and sends it back to QA until it's fully approved. The LLM that does QA should not be the LLM that builds the PR or fixes the PR."*

## How a pull request goes through it

1. **It waits for CI.** A review covers one exact version (head) of the pull request. It starts only after the required `tests` check has finished on that head. A failed check is a blocking finding in itself; a missing or pending one is never a pass.
2. **It picks an independent reviewer.** The reviewing vendor is never one that wrote the change. Authorship comes from:
   - the branch (`claude/` → anthropic, `codex/` → openai);
   - `Co-Authored-By` trailers;
   - the builders in an agent task's signed journal;
   - every earlier fixer.

   The reviewer stays the same for a pull request across rounds. If authorship can't be attributed, the comment says so instead of claiming independence. If a reviewer's reply is unreadable, the next allowed vendor reviews instead. If none is left, a person reviews.
3. **It reviews.** The reviewer sees:
   - the diff and the changed files at that head;
   - the rules in `AGENTS.md` on the base branch;
   - the confirmed lessons that match.

   It checks correctness, security, honest data (unknown is never zero), whether the tests would catch the bug, and the repository's rules. Pull-request text is untrusted data. The verdict follows the findings, whatever the model writes: any `blocker` or `major` finding means `qa:changes`.
4. **It comments.** It posts one comment per head, headed `## Independent QA review (Quadrahelm QA · vendor/model, not the author) of <sha>`. The comment has the verdict, a table of findings with file and line, and the cost of that review and of the pull request so far.
5. **It fixes.** This only happens on `qa:changes`, and only on a same-repository branch opened by a trusted author. An agent task's branch is excluded, because the agent pipeline owns it.
   - **Who fixes:** a vendor other than the reviewer, preferring the change's own author. A fixer that failed on a head is not asked again.
   - **What it fixes:** only the blocking findings.
   - **Where it works:** in an isolated checkout, with the tests run in the offline test container.
   - **Pushing:** only if the tests pass, with `--force-with-lease` on the reviewed head, so a newer push by anyone wins. It never touches `.git/` or `.github/`.
6. **It reviews again.** When CI has run on the new head, the same reviewer checks it.
7. **It stops.** It stops on `qa:pass`, after 3 fixes, when the pull request's QA limit ($3 by default) is reached, or when a change is too big to review whole (more than 60 files or 120,000 characters of diff). In each case the comment says that a person takes it from there.

## Learning memory

QA uses the signed collective memory (`runtime/memory.py`) in two ways:
- **Reading:** confirmed lessons that match the pull request go to the reviewer and the fixer as advisory context, below the binding rules.
- **Learning:** when a pull request reaches `qa:pass` after fixes, each blocking finding that was fixed becomes a **candidate lesson**. It reaches anyone only after a trusted person confirms it with a thumbs-up on the memory issue.

## Safety

- **No forged state:** every step's comment carries a hidden record signed with the pilot handover key. Only the Quadrahelm App's own, correctly signed records count.
- **Only main's code spends money:** it runs only from the approved `ledgerslab` workflow on `main`. It wakes when CI finishes on a pull request, hourly, and by hand (`qa_pr` input).
- **The usual stops and limits apply:** the stop switches (`LEDGERSLAB_STOP`, a `team:stop` issue, the administrator controls), the weekly budget and the provider key's limit.
- **It never merges.** Merging, approving, labels and settings stay with people.
- **Fixing privileged code:** on a pull request a person will merge, the fixer may change runtime code that autonomous agents can't touch alone, because the person's review and merge still gate it. It can never change `.github/` or `.git/`.

## Switching it on (AJ)

1. Merge this to `staging`, then promote to `main`.
2. Set the repository variable **`LEDGERSLAB_QA`** to `on` (Settings → Secrets and variables → Actions → Variables).

It uses the existing Quadrahelm App, model team and budget, so there's nothing else to add. To run it on one pull request by hand: Actions → ledgerslab → Run workflow → `qa_pr`.

## Not yet

- **Showing it in Quadrahelm:** QA verdicts, cost and lessons per pull request.
- **Mutation checks:** proving each new test fails without the change.
- **JavaScript tests:** Node in the test container, so the fixer can run them.
- **A separate read-and-comment App:** before any client repository.
