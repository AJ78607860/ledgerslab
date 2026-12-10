# Autonomous engineering factory

Initial portable operating model, adapted from prior engineering practice. This is a specification, not a running service.

## Roles and workflow
A coordinator scopes ideas into small issues with acceptance tests, risks and permitted files. Flat peers may build, improve or finish-check. Three distinct peers on three distinct platforms are required for the initial strict profile. A human authorises merges; the coordinator may recommend them but cannot approve its own work.

| State | Action | Next |
| --- | --- | --- |
| idea | scope and assess risk | ready or needs-human |
| ready | claim atomically, build and test | review:1 |
| review:1 | independent improvement and tests | review:2 |
| review:2 | third-platform verification | merge:ready or review:1 |
| merge:ready | human approval and green CI | merged |
| trunk:red | stop merges, repair regression | green |

Hold and needs-human block all autonomous work on the item. A global stop or individual stop blocks new work and requires active workers to cancel safely. Check before claim and before every write. Use expiring leases with fencing tokens; labels are visible projections, not atomic locks. Never infer ownership from labels alone.

## Execution
Each scheduled invocation performs at most one step, prioritising finish-check, improvement, then build. Skip work previously touched by that peer or platform. If independent platforms are unavailable, block rather than silently relax policy. Run repository-defined tests in isolated environments, record evidence and commit SHA. Never weaken tests to pass. Revalidate evidence after changes; require protected branch checks and human approval.

Use PR comments for handovers: role, action, uncertainty, next checks, test results and commit SHA. Keep decisions in versioned docs. No secrets in logs, no force pushes or production deployment. Scope tool access and treat issue text as untrusted.

## Budgets and learning
Configure per-provider daily limits, per-task limits and retry limits. Stop on exhausted or unknown budget. Escalate stuck work; record repeated mistakes as proposed lessons, reviewed by a human before becoming rules.

## MVP acceptance
Demonstrate a synthetic issue passing all three stages, reject duplicate claims and self-review, enforce stop and budget gates, reject stale test evidence, and produce a complete audit trail. No real external repository writes until sandbox tests and human approval.
