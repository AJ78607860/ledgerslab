# CI slots: at most two pull requests tested at a time

AJ, 24 December 2026: too many pull requests were being tested and reviewed at once, which cost money for no benefit.

- **Nothing runs without a slot.** A pull request is tested only while it carries the label `ci:go`. Without it, no machine starts.
- **At most two slots.** If more than two open pull requests carry the label, the first two to be given it run and the rest wait. A suite that is still running holds its slot even after its pull request is closed or unlabelled, so no replacement starts beside it. Set the repository variable `CI_SLOTS` to `1` for one at a time, or `3` for three. Slot checks run one at a time across the repository, and a slot counts as taken from the moment its check says go, so two labels added together can never both take the last slot. GitHub keeps only one check waiting: if a third arrives while one waits, the older waiting one is cancelled, and its pull request needs `ci:go` again.
- **No slot, no first test.** A slot is needed to get a passing `tests` check for a head that has not been tested. Removing the label later does not take away a check that already passed on that head, and that head can still merge.
- **A waiting run never looks tested.** GitHub counts a skipped required check as passed, so a waiting run reports as `waiting for a CI slot`, never as `tests`. The required `tests` check stays missing.
- **QA follows CI.** Quadrahelm QA doesn't review a head until `tests` has passed on it, so a new commit without a slot costs no review.
- **Labels never hide a pass.** GitHub reads a required check from the newest run of a workflow on a commit. So no label starts the `ci` workflow: `ci-go` handles `ci:go` by starting the pull request's existing `ci` run again, against the base branch as it is now. Quadrahelm QA's own labels therefore leave a passed `tests` check alone.
- **Always tested:** pushes to `main` and `staging`, and the promotion pull request from `staging` into `main`.
- **Once per merge result.** A pass is reused only when it is this workflow's own `tests` job for the same pull request, the same head and the base branch as it is now. A pass from a branch push, or from before the base branch moved, doesn't count: adding `ci:go` again then tests the head once more. The suite records the merge commit it tested in the name of a step, because GitHub's own record of a pull request's base doesn't move with the branch.
- **Once per commit.** A push to a working branch still starts the `ci` workflow, so Quadrahelm QA shows the new head as pending at once, but it runs no tests: only the pull request's slot does, and reopening or relabelling a head that already passed against the current base does not run them again (reopening shows the earlier pass as a new, short `tests` run). To retest it on purpose, re-run its workflow run from the Actions tab.
- **The promotion ignores labels.** Adding or removing `ci:go` on the `staging` to `main` pull request neither starts nor stops its tests. It never takes a slot, never holds a place in the queue, and its running suite isn't counted.

## Using it

On a pull request from a fork, GitHub doesn't let the label start a run: add `ci:go`, then re-run its `ci` run from the Actions tab.

1. Add `ci:go` to the pull request that is next in line. Adding it starts the tests.
2. When it merges or closes, its slot is free. Removing the label also frees it, and stops a run in progress. Add `ci:go` to the next one.
3. If a third pull request was already labelled and waiting, remove the label and add it again to start it once a running suite has finished. A head that already passed against the current base is not tested again by this.

Agent-built pull requests need a slot too, before their verified work can merge into `staging`.

A branch that hasn't taken in this change still tests its own pushes, because GitHub reads the workflow from the branch itself.
