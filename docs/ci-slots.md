# CI slots: at most two pull requests tested at a time

AJ, 24 December 2026: too many pull requests were being tested and reviewed at once, which cost money for no benefit.

- **Nothing runs without a slot.** A pull request is tested only while it carries the label `ci:go`. Without it, no machine starts.
- **At most two slots.** If more than two open pull requests carry the label, the two with the lowest numbers run and the rest wait. Set the repository variable `CI_SLOTS` to `1` for one at a time.
- **No slot, no merge into `staging`.** GitHub counts a skipped required check as passed, so a waiting run reports as `waiting for a CI slot`, never as `tests`. The required `tests` check stays missing.
- **QA follows CI.** Quadrahelm QA doesn't review a head until `tests` has passed on it, so a new commit without a slot costs no review.
- **Always tested:** pushes to `main` and `staging`, and promotion pull requests into `main`.
- **Once per commit.** A push to a working branch no longer runs the tests a second time.

## Using it

1. Add `ci:go` to the pull request that is next in line. Adding it starts the tests.
2. When it merges or closes, its slot is free. Add `ci:go` to the next one.
3. If a third pull request was already labelled and waiting, remove the label and add it again to start it.

Agent-built pull requests need a slot too, before their verified work can merge into `staging`.

A branch that hasn't taken in this change still tests its own pushes, because GitHub reads the push settings from the branch itself.
