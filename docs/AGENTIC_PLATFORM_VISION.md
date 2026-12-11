# Ledger's Lab Founding Bible v1.0

| | |
| --- | --- |
| Version | 1.0, 11 December 2026 |
| Status | Canonical strategic reference, effective once merged with human approval |
| Supersedes | The founder direction of 10 December 2026 previously held in this file, which it expands without removing any agreed principle (see [Appendix A](#appendix-a-carried-forward-principles)) |
| Tracking | Issue #25 |
| Companion documents | [Engineering rules](../AGENTS.md) (binding rules for every contributor), [Charter](../README.md), [Architecture](architecture.md), [Roadmap](roadmap.md), [Engineering factory](engineering-factory.md), [Runtime](../runtime/README.md), and the forthcoming Master Engineering Blueprint |

This Bible defines **why** Ledger's Lab exists and **what** it is building. The forthcoming Master Engineering Blueprint will define **how**. The Bible does not replace the engineering rules in `AGENTS.md`, repository protections or any approval gate; where they appear to conflict, the stricter control applies until the conflict is resolved through normal review.

## Contents

- [0. How to use this document](#0-how-to-use-this-document)
- [1. Founding thesis](#1-founding-thesis)
- [2. Five levels of ambition](#2-five-levels-of-ambition)
- [3. Ten foundational capabilities](#3-ten-foundational-capabilities)
- [4. Engineering philosophy](#4-engineering-philosophy)
- [5. Scientific and economic hypothesis](#5-scientific-and-economic-hypothesis)
- [6. Learning architecture](#6-learning-architecture)
- [7. Platform architecture and observability](#7-platform-architecture-and-observability)
- [8. Where we are today](#8-where-we-are-today)
- [9. Engineering milestones](#9-engineering-milestones)
- [10. Human governance](#10-human-governance)
- [11. Open-source ambition](#11-open-source-ambition)
- [12. Repository integration](#12-repository-integration)
- [Appendix A: carried-forward principles](#appendix-a-carried-forward-principles)

## 0. How to use this document

**Status labels.** Every statement about capability carries one of these labels, and nothing may be described with a stronger label than the evidence supports:

| Label | Meaning | Evidence required |
| --- | --- | --- |
| **Shipped** | Implemented on `main` and covered by tests or recorded operational evidence | Code, tests, merged PR, run evidence |
| **In review** | Implemented in an open pull request; not merged and not live | Open PR |
| **Proposed** | Agreed target architecture or plan; not yet implemented | Issue or specification |
| **Research** | Long-term research ambition; not a product commitment or deployed capability | This document |

**Principle identifiers.** Sections carry short identifiers so that issues, decisions, experiments and pull requests can cite a principle in a few characters instead of restating it:

| Prefix | Section |
| --- | --- |
| `FB-T` | Founding thesis |
| `FB-L1` to `FB-L5` | Levels of ambition |
| `FB-C1` to `FB-C10` | Foundational capabilities |
| `FB-E1` to `FB-E10` | Engineering philosophy |
| `FB-H` | Scientific and economic hypothesis |
| `FB-M` | Learning architecture |
| `FB-A` | Platform architecture and observability |
| `FB-MS1` to `FB-MS10` | Engineering milestones |
| `FB-G` | Human governance |
| `FB-O` | Open-source ambition |

Cite a principle as `FB-C4` together with a link to its heading, for example `docs/AGENTIC_PLATFORM_VISION.md#c4-adversarial-red-team-and-blue-team-verification`. Cite only the principles that genuinely apply; a citation is a pointer, not a compliance ritual.

## 1. Founding thesis

`FB-T` Ledger's Lab is an AI research and engineering laboratory focused on collective intelligence and autonomous multi-agent systems.

Our core hypothesis is that the future of artificial intelligence lies not only in more powerful individual models, but in the orchestration of multiple intelligences working together, challenging one another, learning collectively and continuously improving.

Our operating philosophy:

> **Give it a task. It does the work. It learns. It improves.**

Each clause is a commitment we must be able to evidence:

- **Give it a task.** A human sets the objective, scope, permissions and budget. The system does not choose its own mandate.
- **It does the work.** Agents discover, claim, build, challenge and verify work autonomously within those bounds.
- **It learns.** Outcomes, successful and unsuccessful, are captured as attributable, versioned knowledge.
- **It improves.** Validated knowledge measurably changes future behaviour, through controlled and reversible promotion.

**Applications.** Caliber is our first practical application and first customer. Arena is our second intended application, subject to authorised integration. Ledger's Lab itself is an internal engineering project and the first workforce to be run on its own platform. Each project keeps distinct permissions and budgets.

**Mission.** Build a governed, self-organising, self-improving collective intelligence capable of autonomous research, discovery and cross-domain knowledge transfer. Ledger's Lab aims to become an AI research laboratory powered by its own collective intelligence.

**EAMAOL is the engine. Collective intelligence is the mission.**

## 2. Five levels of ambition

The levels are cumulative: each depends on the evidence produced by the one below it.

| Level | Name | Ambition | Status |
| --- | --- | --- | --- |
| `FB-L1` | Elastic Adversarial Multi-Agent Orchestration Layer (EAMAOL) | Orchestrate intelligence through elastic, adversarial, model-independent execution | Partly shipped: dispatcher and three-vendor cycle; elastic pool proposed (#10) |
| `FB-L2` | Adaptive AI Workforce Operating System | Manage intelligence across projects, budgets and governance | Partly shipped: control centre, budgets and Control Tower MVP; multi-project operation in review and proposed |
| `FB-L3` | Self-Organising, Self-Improving Collective Intelligence | Compound intelligence through persistent validated memory, dynamic teams and controlled learning | Proposed |
| `FB-L4` | Autonomous Research and Discovery | Generate new knowledge through hypotheses, authorised experiments and independent validation | Research |
| `FB-L5` | Cross-Domain Intelligence Transfer | Generalise validated knowledge across industries with consent, provenance and tenant isolation | Research |

Levels 4 and 5 are long-term research ambitions, not deployed capabilities.

## 3. Ten foundational capabilities

Each capability is defined by what it is, why it matters, how it depends on the others and what evidence would show it works. "Today" states the honest current position.

### C1. Self-learning

- **Definition.** Agents and the collective retain the outcome of every task, including failures, rejected reviews and rework, as structured, attributable records that later work can retrieve.
- **Purpose.** Stop intelligence resetting between tasks; avoid repeating known mistakes.
- **Relationships.** Feeds collective memory (C7) and recursive self-improvement (C2); depends on adversarial verification (C4) to label outcomes honestly.
- **Evidence of success.** Lower repeat-defect rate and rework on comparable tasks; retrieval of relevant prior outcomes shown in task records; improvement attributable to the learned record in a controlled comparison.
- **Today.** Shipped foundations only: signed issue journals, PR handovers and per-request usage records. No retrieval or learning loop exists.

### C2. Recursive self-improvement through validated experiments

- **Definition.** Agents propose changes to their own prompts, configurations, workflows, tools and orchestration strategies; each proposal is an experiment that is independently evaluated, regression tested and approved before promotion.
- **Purpose.** Let the system improve itself without uncontrolled self-modification.
- **Relationships.** Consumes C1 and C7; is checked by C4; is prioritised by C9 evidence on models and C8 resource data; produces findings for C10.
- **Evidence of success.** Promoted changes beat the incumbent on the north-star metric ([FB-H](#5-scientific-and-economic-hypothesis)) with no regression on the evaluation suite; every promotion is reversible and has been rolled back at least once in a drill.
- **Today.** Proposed. The engineering factory already requires repeated mistakes to be recorded as proposed lessons reviewed by a human before becoming rules.

### C3. Self-organisation

- **Definition.** Agents take functions (build, challenge, defend, improve, verify, research) according to objectives, dependencies, capabilities and available resources, rather than holding permanent titles.
- **Purpose.** Fit the team to the work, not the work to a fixed org chart.
- **Relationships.** Requires C6 for capacity and C8 for allocation; constrained by C4's independence rules; informed by C9's evidence about which model suits which function.
- **Evidence of success.** Function assignment changes with task mix; throughput and acceptance hold or improve compared with a static team at comparable cost; no self-approval in audit records.
- **Today.** Shipped in a fixed form: the dispatcher assigns build, improve and verify functions to interchangeable peers and the builder can rotate. Dynamic team formation is proposed.

### C4. Adversarial red-team and blue-team verification

- **Definition.** Independent agents, preferably from different vendors, challenge each other's work: one side attacks assumptions, tests and security; the other defends or repairs. Adversarial means independent challenge and verification, not uncontrolled conflict.
- **Purpose.** Catch defects that a single model or a homogeneous team would miss; make acceptance mean something.
- **Relationships.** Labels outcomes for C1, gates promotions for C2, supplies the signal C5 competes on and constrains C3.
- **Evidence of success.** Defects caught before merge versus after; reviewer disagreement rate; post-merge defect rate below the single-agent baseline.
- **Today.** Shipped: three distinct underlying vendors build, improve and verify the exact head, with a signed journal and exact-head CI (delivered issue #13). Dedicated red-team functions are proposed.

### C5. Competitive intelligence

- **Definition.** Where it pays, several agents or strategies attempt the same task or sub-problem and the best independently verified result is selected; competing approaches are scored transparently.
- **Purpose.** Use diversity of approach to raise quality, and generate comparative evidence about models and strategies.
- **Relationships.** Uses C4 for judging, C8 to decide when competition is worth its cost and C9 for model diversity; outcomes feed C1 and C2.
- **Evidence of success.** Quality uplift from competition exceeds its added cost on the north-star metric; competition is used selectively, not by default.
- **Today.** Proposed. The engineering rules already allow intentional competitions and forbid accidental duplicate work.

### C6. Elastic scaling

- **Definition.** Provision and retire workers according to eligible tasks, dependencies, capacity and budget, with no arbitrary architectural ceiling but real capacity, rate and spending limits enforced.
- **Purpose.** Match workforce size to demand without idle cost or overspend.
- **Relationships.** Supplies capacity for C3 and C5; governed by C8 and the configured budgets in [FB-G](#10-human-governance).
- **Evidence of success.** Deterministic simulation of scaling 1 to 5 to 10 to 1; live validation of ten concurrent agents with independent verification; cost per accepted outcome stable or improving as concurrency rises.
- **Today.** Shipped: simulation with a configurable number of fake peers, atomic leases and duplicate prevention. Elastic pool and live concurrency are proposed (#10).

### C7. Collective memory

- **Definition.** A shared, scoped, versioned store of validated knowledge (decisions, lessons, patterns, evaluations) with provenance and access control, defined in [section 6](#6-learning-architecture).
- **Purpose.** Make intelligence compound across agents, tasks and time.
- **Relationships.** Fed by C1 and C10; read by every function; changed only through C2's validation path; isolated per project and tenant ([FB-G](#10-human-governance)).
- **Evidence of success.** Measurable gains on tasks that retrieve memory versus a memory-off control; every entry attributable and revertible; zero cross-tenant leakage in tests.
- **Today.** Proposed. Versioned docs and the signed journal are the current institutional record.

### C8. Adaptive resource allocation

- **Definition.** Allocate tokens, models, concurrency and time by expected quality-adjusted accepted output, not raw token volume, within configured budgets.
- **Purpose.** Spend where it produces accepted outcomes.
- **Relationships.** Steers C3, C5, C6 and C9; uses telemetry from [FB-A](#7-platform-architecture-and-observability); bounded by human-set budgets.
- **Evidence of success.** Lower cost per independently accepted, quality-adjusted outcome versus fixed allocation, including review and rework costs.
- **Today.** Shipped controls, not adaptation: hour, day, week and month budgets by provider, model, project, agent and function, enforced transactionally; the provider's own key limit remains the outer cap. Adaptive allocation is proposed.

### C9. Model independence

- **Definition.** Agents run across OpenAI, Anthropic, Grok, Gemini and other authorised providers behind provider-neutral interfaces; selection is evidence-driven and providers are replaceable.
- **Purpose.** Avoid lock-in, gain diversity for verification and choose models on measured merit.
- **Relationships.** Enables C4's vendor independence and C5's diversity; supplies evidence to C8.
- **Evidence of success.** A provider can be swapped by configuration with no code change; per-function model performance is measured on the north-star metric.
- **Today.** Shipped: provider adapters, configurable model lists and individual model switches. Evidence-driven automatic selection is proposed.

### C10. Autonomous research and discovery

- **Definition.** The collective forms hypotheses, designs and runs authorised experiments, and has findings independently validated before they enter institutional knowledge.
- **Purpose.** Generate new knowledge, starting with knowledge about orchestration itself.
- **Relationships.** The culmination of C1 to C9; its findings feed C7 and, with consent, cross-domain transfer ([FB-L5](#2-five-levels-of-ambition)).
- **Evidence of success.** Pre-registered hypotheses, reproducible experiments and independently replicated findings; no finding promoted without replication.
- **Today.** Research.

### How the capabilities fit together

Model independence (C9) and elastic scaling (C6) supply diverse capacity. Adaptive allocation (C8) and self-organisation (C3) decide who does what. Adversarial verification (C4) and competition (C5) turn work into trustworthy outcomes. Self-learning (C1) and collective memory (C7) retain those outcomes, and recursive self-improvement (C2) turns them into validated change. Autonomous research (C10) applies the whole loop to new questions.

## 4. Engineering philosophy

| ID | Principle |
| --- | --- |
| `FB-E1` | Functions, not permanent titles or hierarchies: implementation, challenge, defence, review and verification. |
| `FB-E2` | Agents dynamically organise according to objectives, capabilities and available resources. |
| `FB-E3` | Agents independently challenge and verify each other's work. Independent reviewers must not approve their own work. |
| `FB-E4` | Intelligence and validated knowledge must compound over time. Intelligence should compound, not reset. |
| `FB-E5` | Agents learn from both successful and unsuccessful outcomes. |
| `FB-E6` | Model selection is provider-independent and evidence-driven. |
| `FB-E7` | Scale dynamically according to demand, capacity and configured budgets. Start with ten concurrent agents after proving one reliable end-to-end cycle; scale towards 100 or 200 when justified. No arbitrary architectural ceiling, but enforce real capacity, rate limits and spending limits. |
| `FB-E8` | Avoid unnecessary bureaucracy, duplicated rules and hard-coded limits. Budgets and limits are configuration, not code. |
| `FB-E9` | Maintain central configuration and governance. |
| `FB-E10` | Reuse and improve existing infrastructure rather than unnecessarily rebuilding it. Evolve the existing runtime; do not replace it or disrupt Caliber. |

Execution properties the engine must keep: dependency-aware dispatch, durable queues, atomic claims, isolated workspaces, heartbeat, bounded retries, cancellation and recovery. Ethos: functions over titles; collaboration strengthened by independent challenge; measurable resource allocation; verifiable, transferable knowledge; provider independence; human authority; evidence before claims.

## 5. Scientific and economic hypothesis

`FB-H` **Hypothesis.** A governed multi-agent collective can outperform strong individual agents and static multi-agent teams at comparable total cost.

**North-star metric.** Cost per independently accepted, quality-adjusted outcome, including the cost of failures, reviews, rework, defects and human intervention.

**Measures.** Every experiment and pilot reports, where available:

| Measure | Notes |
| --- | --- |
| Quality | Independent assessment against acceptance criteria |
| Reliability | Share of attempts that reach an accepted outcome |
| First-pass acceptance | Accepted without rework |
| Defects | Found before merge and after merge |
| Rework | Additional cycles and their cost |
| Token consumption | Input, output, cached and reasoning, as provider-reported |
| Total cost | Model spend plus review and rework; provider-reported and runtime-estimated figures kept separate |
| Execution time | Wall-clock from claim to accepted outcome |
| Human intervention | Count and time of human actions required |

**Baselines.** Compare against a strong single agent and a static multi-agent team on the same tasks and comparable total cost.

**Rules of evidence.**

- Never optimise for PR volume or token reduction alone. No rewards for raw PR volume.
- Never present unvalidated hypotheses as proven results. Mark missing measurements as unavailable with a reason, never as zero.
- A registered agent, specification or open issue alone is not proof of execution. Success requires working code, reproducible tests and measured operational evidence.

**Potential defensibility.** If the hypothesis holds, durable advantage comes from validated institutional memory, orchestration methods and discoveries, not from any single model.

## 6. Learning architecture

`FB-M` Learning is organised in five layers, each narrower in who may write and broader in who may read:

| Layer | Holds | Written by | Scope | Promotion to next layer |
| --- | --- | --- | --- | --- |
| Individual agent memory | Working context, task notes, self-assessments for one agent and task | That agent | One agent, one project | Outcome recorded and independently verified |
| Collective memory | Task outcomes, reviewer findings, failures, patterns and model performance | Agents through the runtime | One project | Repeated, independently validated pattern proposed as a lesson |
| Validated institutional knowledge | Reviewed lessons, rules, prompts, configurations and decisions | Promotion path only | Ledger's Lab, or one customer project | Human-approved via pull request or the configured approval gate |
| Research findings | Hypotheses, experiment designs, results and replications | Research functions | Per study | Independent replication before citation as a finding |
| Cross-domain knowledge | Abstracted, de-identified knowledge cleared for reuse in another domain | Promotion path only | Explicitly authorised domains | Consent, provenance, IP and tenant-isolation review |

**Properties.** All learning must be:

- **Persistent**: survives restarts and agent turnover.
- **Versioned**: every change is a new version; history is kept.
- **Attributable**: records the agent, function, exact model, provider, task and evidence behind it.
- **Measurable**: its effect on the [north-star metric](#5-scientific-and-economic-hypothesis) can be tested against a control.
- **Reversible**: any promotion can be rolled back to a known version.

**Self-improvement loop.** Agents may propose improvements to their own prompts, configurations, workflows, tools and orchestration strategies. A proposal is promoted only after:

1. it is recorded as a versioned, attributable change with its hypothesis and expected effect;
2. an independent agent evaluates it, preferably from a different vendor;
3. it passes regression testing on the evaluation suite and the repository's tests;
4. it passes the applicable approval gate (a human-approved pull request for anything that changes governed behaviour);
5. it is monitored after promotion, with rollback on regression.

**No uncontrolled self-modification.** No agent may change its own permissions, budgets, approval gates, controls or governing documents, and no learned change takes effect outside the loop above.

## 7. Platform architecture and observability

`FB-A` **Adaptive AI Workforce Operating System.** The complete platform: it manages objectives, projects, permissions, budgets, human approvals, audit, observability and evidence-based improvement across an AI workforce.

**EAMAOL.** The core execution engine and chosen technical name. Elastic means provisioning and retiring workers according to eligible tasks, dependencies, capacity and budget; adversarial means independent challenge and verification, not uncontrolled conflict. It is a layer coordinating agents, not a single agent, and a component of the operating system, not a competing product.

**Control Towers.** Two dashboards: Ledger's Lab's master cross-project dashboard and Caliber's local dashboard for its existing agents. Both use a shared, versioned telemetry contract: stable agent ID, function, exact model, provider, heartbeat, task, dependencies, PR, CI, blockers, review status, tokens, cost and latency. Distinguish verified live activity from GitHub activity and unknown data. Read-only first.

**Projects.** Caliber is customer one; Arena is customer two, subject to authorised integration; Ledger's Lab is an internal engineering project. Maintain distinct project permissions and budgets.

The layered design is in [architecture.md](architecture.md) and the operating model in [engineering-factory.md](engineering-factory.md). Detailed engineering design belongs in the Master Engineering Blueprint.

## 8. Where we are today

This section states only what the repository shows as of 11 December 2026. Update it when status changes.

### Shipped

- **Event-driven dispatcher** for a flat team of interchangeable peers: atomic expiring leases with fencing tokens, finish-check then improve then build priority, dependencies, holds and stops, and no peer or underlying vendor touching the same task twice ([runtime](../runtime/README.md), issue #4, PRs #5 and #6).
- **Read-only Caliber access** through a GitHub App: `verify-caliber` proves a read-only installation token, and tokens carrying any write permission are refused. Paid Caliber workflows stay inactive until an administrator enables them.
- **Three-vendor build, improve and verify cycle** with a signed issue journal and exact-head CI, delivered for issue #13 through PR #21, which a human approved and merged. That is one demonstrated cycle, not yet evidence of reliability across many tasks.
- **Control Tower MVP**: a local, read-only dashboard over real GitHub and ledger data that shows unknowns as unknown (PR #9; issue #8 remains open for further work).
- **Administrator control centre**: master kill switch, model, project and agent switches, and configurable budgets enforced inside the runtime with an append-only audit log (PR #17).
- **Local telemetry**: per-request tokens, estimated cost and latency, with no prompts, payloads or credentials stored.
- **Simulation** with fake workers and a configurable number of peers, at no cost.

### In review (not merged, not live)

- **Phase 1 autonomous dispatch** (PR #24): discovery of eligible issues and one switch for autonomous runs of the existing signed three-vendor cycle.
- **Hosted Control Tower with sign-in and signed run ingest** (PR #22).
- **Agent prompt turn budget and docs-only scope** (PR #20).

### Proposed

Elastic worker pool and live ten-agent concurrency (#10), extended telemetry and coverage (#12), Caliber's local Control Tower on the shared contract, collective memory, the self-improvement loop, controlled orchestration experiments against baselines, and Arena integration subject to authorisation.

### Research

Autonomous research and discovery ([FB-L4](#2-five-levels-of-ambition)) and cross-domain intelligence transfer ([FB-L5](#2-five-levels-of-ambition)).

## 9. Engineering milestones

Milestones are ordered by dependency and have no committed dates. Each closes only on the stated evidence and a human decision.

| ID | Milestone | Exit evidence | Status |
| --- | --- | --- | --- |
| `FB-MS1` | Demonstrate reliable autonomous issue-to-reviewed-PR execution | Repeated cycles with signed three-vendor journals, exact-head CI, cost records and human merge decisions; reliability rate reported | In progress: one cycle shipped (#13) |
| `FB-MS2` | Establish continuous task discovery and dispatch | Eligible issues discovered and dispatched without per-task manual dispatch, with stops, holds and budgets honoured | In review (PR #24) |
| `FB-MS3` | Validate ten concurrent agents with independent verification | Deterministic 1 to 5 to 10 to 1 simulation, then a live ten-agent run with no duplicate claims, no self-approval and cost per accepted outcome reported | Proposed (#10) |
| `FB-MS4` | Progressively scale towards larger workforces when justified by evidence | Each step up justified by stable or improving north-star metric at the previous size | Proposed |
| `FB-MS5` | Establish Ledger's Lab and Caliber Control Towers using shared telemetry | Both dashboards on one versioned telemetry contract, read-only first | Partly shipped (Ledger's Lab MVP); rest proposed (#8, #12) |
| `FB-MS6` | Introduce persistent collective memory | Versioned, attributable, reversible, project-isolated store with reviewed promotion | Proposed |
| `FB-MS7` | Demonstrate measurable improvements from learning | Controlled memory-on versus memory-off comparison on the north-star metric | Proposed |
| `FB-MS8` | Conduct controlled orchestration experiments against baseline systems | Pre-registered comparison against single-agent and static-team baselines at comparable cost | Proposed |
| `FB-MS9` | Progress towards autonomous research and discovery | Agent-proposed hypothesis, authorised experiment and independently replicated finding | Research |
| `FB-MS10` | Validate authorised cross-domain knowledge transfer | Consented, de-identified transfer with provenance and tenant isolation, and a measured benefit | Research |

**Delivery priorities carried forward.** The working Control Tower MVP on real available data came first and did not wait for runtime scaling (#8). Project-aware dispatch is repaired and verified under existing approval gates (#4). Ten concurrent agents are validated before higher workloads, measuring throughput, cost per accepted task, reliability and quality. Authorised projects and controlled adaptive optimisation follow. Dispatcher #4, Control Tower #8 and the EAMAOL upgrade #10 are coordinated rather than duplicated.

**Flagship case study.** Once the workforce is reliable, commission it to research, design, build, challenge and test the new ledgerslab.ai website using this thesis. A human approves before deployment; record cost, quality, time and intervention as a case study. This is a subsequent contained pilot, not a prerequisite for #10.

## 10. Human governance

`FB-G` Humans retain authority over:

- objectives and scope;
- permissions and credentials;
- budgets and spending limits;
- consequential external actions;
- production deployment;
- merge approval.

**Preserved controls.** Independent verification, security, privacy, auditability, project isolation, rollback, kill switches and every existing approval requirement remain mandatory: the single human approver, the two AI reviews required by the runtime's merge gate (never counted as GitHub approvals), branch protection with exact-head CI, least privilege, scoped credentials, sandboxing and the stop controls described in [AGENTS.md](../AGENTS.md) and the [runtime guide](../runtime/README.md). Security testing happens only within authorised scope.

**Cross-domain learning** must respect consent, confidentiality, intellectual property and tenant isolation. Customer data and proprietary code never leave their project without explicit authorisation, and Caliber's proprietary code and data are never published.

**Proportionate governance.** This Bible adds no new approval layer. Controls should be as strong as the risk requires and no heavier; removing a control still requires normal review.

## 11. Open-source ambition

`FB-O` Ledger's Lab aims to develop its core collective intelligence infrastructure as an open-source platform under Apache 2.0, subject to licence compatibility, intellectual property review and protection of confidential information. The repository already carries the Apache 2.0 [licence](../LICENSE); publishing it, or any component, is a separate human decision after that review. Customer code, data and confidential information are excluded. The longer-term community vision, including open contributions, hackathons and Agent Olympics, is set out in the [charter](../README.md).

## 12. Repository integration

- **Canonical status.** This file is the single strategic source of truth. Other documents link to it rather than restate it. If another document disagrees on strategy, raise it and fix the other document or amend this one through a pull request.
- **Who reads it.** [AGENTS.md](../AGENTS.md) directs every human and AI contributor to read and follow it.
- **Where it is cited.** Engineering issues, architectural decisions, research experiments, specifications and material pull requests name the relevant `FB-` identifiers, as prompted by the issue and pull request templates in `.github/`. Small fixes and routine maintenance need no citation.
- **Bible and Blueprint.** The Bible says why and what. The forthcoming Master Engineering Blueprint will say how, and must cite the Bible principles it implements.
- **Amendments.** Change this document through a normal pull request with human approval. Increment the version (minor for clarifications, major for changes to the thesis, levels, capabilities or governance) and update [section 8](#8-where-we-are-today) whenever capability status changes.

## Appendix A: carried-forward principles

Every principle in the founder direction of 10 December 2026 is preserved. This table shows where each now lives.

| Earlier section | Now in |
| --- | --- |
| Product and technical architecture (operating system, EAMAOL definitions) | [Section 7](#7-platform-architecture-and-observability) |
| Execution principles (providers, functions, 10 then 100 or 200 agents, dispatch properties, token allocation, governance, no uncontrolled self-modification) | [Sections 3](#3-ten-foundational-capabilities), [4](#4-engineering-philosophy), [6](#6-learning-architecture) and [10](#10-human-governance) |
| Customers and observability (Caliber, Arena, Control Towers, telemetry contract) | [Sections 1](#1-founding-thesis) and [7](#7-platform-architecture-and-observability) |
| Delivery priorities and acceptance | [Sections 5](#5-scientific-and-economic-hypothesis) and [9](#9-engineering-milestones) |
| Ultimate mission | [Section 1](#1-founding-thesis) |
| Five levels of ambition | [Section 2](#2-five-levels-of-ambition) |
| Ethos and economic thesis | [Sections 4](#4-engineering-philosophy) and [5](#5-scientific-and-economic-hypothesis) |
| MVP and pilot (coordination of #4, #8, #10; 1 to 5 to 10 to 1 simulation; collective memory; ledgerslab.ai case study; Caliber and Arena) | [Sections 8](#8-where-we-are-today) and [9](#9-engineering-milestones) |
| "This vision supplements existing charter and engineering rules; conflicts must be resolved through normal review" | Header and [section 12](#12-repository-integration) |
