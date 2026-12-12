# Autonomous cycle glossary

**Builder.** The model that makes the change on the task’s branch and opens a draft pull request. If a review rejects the change, the builder normally revises it and reruns the tests.

**Failover.** If a builder gets no result after three build attempts, the system can hand the build to a vendor that has not already failed on that task. This can happen at most twice per task, and only if at least 30% of the task budget is both unspent and available to spend that week.

**Improver (second review).** A model from a different vendor than the builder that independently reviews the change, challenges it and can edit it to improve it.

**Needs-human.** The `needs-human` issue label pauses automatic work so a person can decide what to do next. When the system applies it, it explains why in a comment.

**Promotion PR.** The pull request from `staging` to `main` that brings checked changes into production. Only a human can approve and merge it.

**Stage.** A phase of work, such as building, reviewing or verifying. The system runs tests itself at each stage, and a failed stage gets up to three attempts with the same model.

**Staging.** The branch where the system merges changes after two independent reviews pass and the repository’s automated checks pass on the exact verified commit. These changes do not reach `main` until a human merges the promotion pull request.

**Step.** A unit of a model’s work within one run, not a whole stage. An autonomous code task allows 40 steps per agent run, though the budget can stop work sooner.

**Task.** A piece of work described in a GitHub issue, with the requested change and how to tell when it is done. Labels such as `agent-task` and `ready` mark it for automatic work once the other conditions are met.

**Task budget.** The spending limit for one task, usually set by its size unless the issue specifies an amount. Model calls count against it across runs, and when it is used up the task stops for a human decision.

**Unreadable reply.** A model reply from which the system cannot extract an action, for example because it is empty, malformed or cut off. Up to six retries per agent run do not use a step, but every call still counts towards the task budget.

**Verifier (third review).** The third vendor’s model tries to break the change with tests before carrying out the final check. It verifies the exact commit that was tested without changing it.

**Weekly ceiling.** The overall weekly spending limit: a team waits if its task budget does not fit alongside those of the other teams starting in the same run. The model provider’s key limit enforces the hard cap across runs.
