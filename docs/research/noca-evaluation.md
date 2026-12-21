# NVIDIA NOCA evaluation for Ledger’s Lab

**Decision: skip for now.** Do not import or run NOCA or change the engineering worker. The licence is a blocker, the security boundary is unverified, and a desktop driver would not replace the controls that make the current git-based pipeline reviewable. Revisit if a specialist task needs an app with no suitable API and the evidence below is available. This is a research note, not an adoption commitment ([Founding Bible: engineering milestones](../AGENTIC_PLATFORM_VISION.md#9-engineering-milestones)).

## Evidence, licence and provenance

The starting points supplied in issue #222 are the [NVIDIA-hosted NOCA overview][overview] and the [arXiv record identified as the security paper][paper]. The tools for this evaluation provide no web access, so neither page was inspected. The links are pointers for human review, not evidence that the pages substantiate the issue’s claims. No upstream code was inspected or executed. The name “NVIDIA-Labs Open Computer Agent” and the attribution to NVIDIA Labs come from the issue’s description of the [overview][overview]. The documentation URL is on `docs.nvidia.com`; that does not establish who publishes the software, maintains it, or signs its releases. The publisher of the distribution and the current maintainers are **unverified** ([overview][overview], [paper][paper]).

**Exact licence: not confirmed. Apache 2.0 compatibility: undetermined.** Do not infer licensing from “open-source” in the issue or from a paper’s publication terms. Before importing anything, have a human confirm the authoritative release and version, publisher and maintainers, exact licence and notices for the distribution and bundled components, and compatibility for the intended use with [Ledger’s Lab’s Apache 2.0 licence](../../LICENSE). Until then, **no NOCA code, binaries or images may be imported**. The [overview][overview] is the starting point for locating the release and licence evidence, not a substitute for it.

## Security model: what would need to be verified

No item below is verified in upstream docs or code here. The topics come from issue #222; the [overview][overview] and [paper][paper] are the proposed evidence sources. Treat any upstream design claim as a claim until matched to the intended release and tested. Recording an action is not the same as preventing it or furnishing an independent audit trail.

| Area | Evidence status | Required before a pilot |
| --- | --- | --- |
| Sandbox vs. target | **Unverified** ([overview][overview], [paper][paper]): no confirmed isolation boundary or mapping of which actions run where. | Map the controller, agent sandbox and target VM, including network paths, mounts, data flows and teardown. Require a disposable target with no route to the engineering worker or production. |
| Credentials outside the sandbox | **Unverified** ([overview][overview], [paper][paper]): no confirmed mechanism for keeping credentials out of agent reach. | Keep provider and controller secrets outside the sandbox and target; check that agent-visible inputs, outputs and recordings do not expose them. No production accounts, tokens or browser profiles in the target. |
| Approval gates | **Unverified** ([overview][overview], [paper][paper]): no confirmed action coverage or enforcement point. | Enforce Lab policy before any consequential action, outside the agent’s control. Denials and unavailable approval services must fail closed across every enabled interface. |
| Recording and audit | **Unverified** ([overview][overview], [paper][paper]): no confirmed recording coverage, access controls or integrity guarantees. | Correlate run, action, approval and outcome IDs in Lab-owned audit events. Check for gaps, limit access and retention, and redact sensitive content before export. Treat any vendor recordings as supplemental evidence. |

## Fit with Ledger’s Lab

- **Isolated worker goal:** The [proposed architecture](../architecture.md) gives the control plane responsibility for budgets and cancellation and calls for isolated execution, scoped permissions, approval gates and append-only audit. Consider NOCA only as a tool behind those controls, not as the source of them.
- **Durable worker:** The [current worker](../worker.md) runs each task as a process, resumes from a signed journal and runs agent-written tests in a restricted container away from credentials. A desktop session is not a substitute for restart and stop semantics or reproducible, isolated test execution.
- **Git and independent review:** Today’s workflow operates on [git workspaces](../../runtime/workspace.py) and [commit-specific pipeline stages](../../runtime/live_pilot.py). It uses three distinct underlying vendors to build, improve and verify; the [milestone](../AGENTIC_PLATFORM_VISION.md#9-engineering-milestones) calls for signed journals, exact-head CI and human merge decisions. The issue describes NOCA as driving desktops, browsers and terminals ([overview to verify][overview]); even if confirmed, leave ordinary code edits, tests and reviews on the current git path. Extra desktop state would make these tasks harder to reproduce without adding a needed capability.
- **Potential use:** A future specialist could read a report from a UI-only app on a disposable target and return structured findings for human review. Prefer an existing scoped API when it can do the job. This is a proposed use, not a tested NOCA capability.

## Integration sketch (conditional, not a change request)

If the relevant surfaces are confirmed in the [overview][overview], choose **one** for an initial experiment. A CLI could be wrapped in a bounded, typed Lab tool rather than exposed as a general shell. An HTTPS controller API could sit behind a trusted Lab adapter that authenticates, binds the session to the task, enforces approvals, and handles timeouts and cancellation. An MCP adapter could expose only the approved actions with the same policy checks; do not auto-enable discovered tools. NOCA’s CLI, controller endpoints, authentication, and MCP support are all **unverified** ([overview][overview]).

For model calls, keep routing in the Lab control plane. Reuse the [existing OpenRouter budget and vendor controls](../../runtime/README.md#provision-before-preflight) if compatible, or evaluate the AJ LLM Layer as an alternative behind the same accounting and policy contract. Direct NOCA support for either route and the AJ LLM Layer’s interface are **unverified** ([overview for NOCA provider support][overview]; AJ LLM Layer named in issue #222). Require attribution to the actual model and underlying vendor, usage records, and fail-closed budget enforcement; do not let a router silently collapse independent review into one vendor.

Any implementation requires human review and authorisation under the [workspace safeguard policy](../../runtime/workspace.py) and [human governance rules](../AGENTIC_PLATFORM_VISION.md#10-human-governance):

- **Runtime:** adapter and action allowlist, task/session mapping, approval and cancellation, audit and spend accounting, plus tests. Preserve the existing git pipeline.
- **Workflows:** a separately authorised, opt-in path with bounded runs and a stop control; no changes to engineering CI or automatic enablement.
- **Hosts:** separate sandbox host and disposable target, with reviewed networking, image provenance, logging, cleanup and patching.
- **Credentials:** human-provisioned, scoped identities held on the trusted side; review storage, access and revocation. Never let an agent change these safeguards.

## Requirements and planning cost

NOCA’s supported **host OS**, **Docker** requirement and supported **target VM** OS, sizing and hypervisor are **unverified** ([overview][overview]). For a cost placeholder only, assume a Linux host using Docker for one sandbox and one separate disposable Linux target VM. This is a sizing scenario, not a compatibility statement. Do not assume the [Lab worker’s Docker requirement](../worker.md#host) applies to NOCA.

For one always-on sandbox host and one target, budget **roughly $20–$40/month in compute as a placeholder**, assuming $10–$20 per host per month × 2. These are illustrative input assumptions, not verified rates, a vendor quote or minimum sizing. Storage, network, recording retention, model usage and any target OS licences are extra and unverified. Confirm upstream sizing and obtain a dated quote before approving spend. The $5 issue budget is for this evaluation; this note does not authorise a paid run.

[overview]: https://docs.nvidia.com/noca/docs/overview
[paper]: https://arxiv.org/abs/2612.29645
