# Proposed architecture

Strategic context: [Founding Bible](AGENTIC_PLATFORM_VISION.md#7-platform-architecture-and-observability).

Status: design proposal, not implemented.

## Layers
- Interfaces: CLI, API and MCP adapters; optional chat and collaboration integrations.
- Control plane: task registry, scheduler, event-driven orchestration, model routing, budgets and cancellation.
- Governance: identities, scoped permissions, policy checks, approval gates and append-only audit events.
- Execution: isolated agent workers, tool adapters, secret references, timeouts and resource limits.
- Knowledge: scoped shared memory, provenance, retention and access controls.
- Evaluation: executable specifications, reproducible test environments, independent scoring and red-team challenges.
- Specialist agents: domain-specific capabilities built on the same contracts.

## First vertical slice
A human submits a synthetic engineering task. The orchestrator assigns an isolated worker; the worker produces an artefact; an independent evaluator runs acceptance tests; a human reviews the result. Record all transitions and costs. Deny unauthorised tools by default.

Start with Python as a provisional implementation choice, provider-neutral interfaces and local execution. Decide storage and deployment through documented architecture decisions after the vertical slice. No production credentials or proprietary Caliber dependencies.
