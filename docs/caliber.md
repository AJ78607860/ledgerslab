# Switching Caliber on

Caliber (`AJ78607860/Caliber`, private) is the first client. Ledger's Lab works on it through pull requests only and never merges into `ledger/core`. This page lists what a person must do before agents spend money on Caliber, and in which order. Nothing here starts by itself.

State on 19 December 2026:

- The Ledger's Lab Pilot App is installed on Caliber. Staging's GitHub connector reads it (17 repositories visible).
- Caliber's queue holds 5 open issues labelled `agent-task` + `ready` (#250, #252, #254, #255, #256).
- `ledger/core` has an active ruleset with these rules: no deletion, no force-push, and the checks `test (postgres)` and `test (sqlite)` from GitHub Actions. It has no bypass actors. It does **not** yet require a person's approval of a pull request.

There are two routes. Pick one.

## Route A: Quadrahelm → Projects (recommended)

This is the route the GitHub connector was built for (#143, #107). The Tower checks what the runner checks, signs each task's budget cap, and the hourly `missions` workflow (main only) builds each task. One AI builds, a different one reviews, then it is red-teamed and verified at the exact head in the offline test container. It never merges.

1. **Caliber's branch rules (Caliber settings, AJ).** On the `ledger/core` ruleset, add "Require a pull request before merging" with these options:
   - at least 1 approval;
   - dismiss stale approvals;
   - require approval of the most recent push.

   Keep the two required checks and no bypass. Without this, Go refuses Caliber. This changes how Caliber's own merger works, so it is AJ's decision.
2. **Founder setup, once.** This is listed in [multi-tenant.md](multi-tenant.md#customer-flow) step 4:
   - open and lock a "missions" issue, and set `LEDGERSLAB_MISSIONS_ISSUE`;
   - create the `ledgerslab-missions` environment;
   - add `LEDGERSLAB_APP_ID` (variable) and `LEDGERSLAB_APP_PRIVATE_KEY` (secret) for the App, with the administrator control key and trusted ids the records are signed with;
   - give the App contents, pull requests and issues **write**, and accept that change on Caliber.

   The full list is in that section.
3. **Promote staging to `main`.** Production then has the connector. Set `LEDGERSLAB_APP_SLUG=ledger-s-lab-pilot` on the production service; staging already has it.
4. **In Quadrahelm → Projects:** switch Caliber on, with branch `ledger/core`, its test command and a weekly budget. Then give a mission ("build the next eligible work"), check the plan and each task's cap, and press **Go**.

## Route B: the `caliber-agent` workflow

This route is older. It hands verified work to Caliber's own merger with `cto:final`, so it fits Caliber's current review flow without a new branch rule.

1. **Environment `ledgerslab-caliber-dispatch`:**
   - require a reviewer;
   - do not allow administrators to bypass;
   - prevent self-review (advised).

   The runtime reads the environment and refuses to run without the first two. It does not check self-review prevention.
2. **A separate Caliber App.** `CALIBER_APP_ID` must differ from `LEDGERSLAB_PILOT_APP_ID`; the runtime refuses the same App. Set these:
   - `CALIBER_APP_ID` and `CALIBER_INSTALLATION_ID`, as variables;
   - `CALIBER_REPOSITORY` and `CALIBER_APP_PRIVATE_KEY`, as secrets;
   - `CALIBER_TEST_COMMAND`, as a variable.
3. **Check for free.** Actions → `caliber-readonly` → mode `verify`, then `onboard`. Both are read-only and cost nothing.
4. **Budget.** Set `LEDGERSLAB_BUDGET` for the run. The OpenRouter key's own limit still applies.
5. **Switch on.** Set `LEDGERSLAB_CALIBER_DISPATCH_ENABLED=true`. Then go to Actions → `caliber-readonly` → mode `smoke` on `main`, then `caliber-agent` on `main`.

## On both routes

- Paid Caliber jobs run only from `main`, so only code a person merged spends money. They also obey the kill switch, `LEDGERSLAB_STOP`, `team:stop` and the control issue.
- Caliber's code and data never leave Caliber. Logs show stages, vendors, booleans, counts and costs only.
- Ledger's Lab does not approve or merge Caliber's pull requests. AJ and Caliber's own reviews (QA, Claude, Bugbot) do.
