---
type: adr
title: "ADR-0005: Temporal Workflow Engine for Long-Running Operations"
description: "Architectural Decision Record establishing Temporal as the primary workflow orchestration engine for asynchronous dataset conversion and distributed evaluation."
resource: "services/orchestrator/src/ge_orchestrator/run_workflow.py"
tags:
  - adr
  - temporal
  - workflows
  - orchestration
  - reliability
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - ".notes/tickets/functional/cancelled/154-multi-task-run-groups.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/temporal-orchestration.md"
  - "okf/runbooks/worker-loop.md"
depends_on: []
implements: []
supersedes:
  - ".notes/Research/sandbox-providers-and-byok.md"
---

# ADR-0005: Temporal Workflow Engine for Long-Running Operations

## Status
Accepted

## Date
2026-08-27

## Context
Initial implementations of worker execution loops relied on PostgreSQL database lease polling (`FOR UPDATE SKIP LOCKED`). While suitable for simple short-lived jobs, this model failed to provide necessary guarantees for complex multi-phase workloads:
- **Long-Running Conversions**: Converting 500 tasks with image builds and CAS hashing takes hours, causing database connection timeouts and blocking workers.
- **Stage-Aware Retries**: A transient LLM rate limit during verification required re-executing the entire agent interaction from scratch, wasting compute and API budget.
- **Distributed Coordination**: Coordinating multi-task run campaigns with concurrency limits, timeouts, and aggregations required ad-hoc, brittle table schemas.

## Decision
We adopt **Temporal** (`services/orchestrator/`) as the central durable workflow orchestration engine for General Environments:

1. **Event-Sourced Workflows**: All complex asynchronous processes (Dataset Conversion, Task Runs, Multi-Task Campaigns) are modeled as Temporal workflows.
2. **Activity Decoupling**: Remote execution calls, GCS uploads, and database writes are packaged into idempotent Temporal Activities.
3. **Stage-Aware Error Recovery**:
   - Workflows preserve state between Agent Phase and Grader Phase.
   - Transient grader failures trigger activity retries without invalidating completed agent execution state.
4. **Resilience to Node Termination**: Worker processes can crash or restart without losing workflow progress or creating orphan database records.

## Consequences

### Positive
- High reliability and durability for multi-hour evaluation campaigns.
- Complete execution history and timeline visualization out of the box.
- Decouples API services and workers from direct state machine management.

### Negative
- Requires operating a Temporal cluster or local Temporal development server (`mise run temporal-dev`).
- Developers must adhere to Temporal determinism constraints within workflow code.

## Implementation status — 2026-09-05

The shipped orchestrator registers dataset publication and image workflows. Ordinary evaluation execution still uses the PostgreSQL worker queue. `RunWorkflow` exists but is not registered by that entrypoint. See the reconciled [orchestration architecture](../architectures/temporal-orchestration.md); the decision below is retained as history.
