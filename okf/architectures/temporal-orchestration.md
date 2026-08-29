---
type: architecture
title: "Temporal Workflow Orchestration Architecture"
description: "Durable workflow orchestration for long-running dataset conversion, distributed batch runs, and multi-task evaluation campaigns."
resource: "services/orchestrator/src/ge_orchestrator/run_workflow.py"
tags:
  - architecture
  - temporal
  - workflows
  - orchestration
  - distributed-systems
  - retry-policy
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - ".notes/issues/pr-132-ticket-155-stage-retry-review.md"
  - ".notes/tickets/functional/154-multi-task-run-groups.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/runbooks/worker-loop.md"
depends_on:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
implements:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
supersedes:
  - ".notes/issues/pr-132-ticket-155-stage-retry-review.md"
---

# Temporal Workflow Orchestration Architecture

## Overview and State Machine Design

`general-environments` utilizes Temporal as its core durable workflow engine (`services/orchestrator/src/ge_orchestrator/`), governing asynchronous, distributed, and long-running operations. Replacing error-prone database row locking (`FOR UPDATE SKIP LOCKED`) with event-sourced workflow state machines guarantees high reliability, transparent observability, and resilient recovery from worker crashes.

```
                               TEMPORAL WORKFLOW ARCHITECTURE

    [ Client / API ] ---> Temporal Client ---> Temporal Server (State History & Queues)
                                                    |
         +------------------------------------------+------------------------------------------+
         |                                          |                                          |
         v                                          v                                          v
   [ DatasetConversionWorkflow ]              [ TaskExecutionWorkflow ]                 [ MultiTaskCampaignWorkflow ]
   - Fetch native repo sources                - Lease sandbox instance (VM 1)            - Enqueue 500 tasks in parallel
   - Chunk & normalize tasks                  - Materialize CAS task bundle              - Fan-out to worker activity pools
   - Compose & tag OCI images                 - Execute agent harness                    - Monitor pass@k sample rounds
   - Emit CAS blobs & manifest                - Collect artifacts to CAS                 - Aggregate CTRF score reports
   - Trigger synchronous DB import            - Lease verifier instance (VM 2)           - Emit campaign completion event
                                              - Run RewardKit grading
                                              - Ingest evidence & update state
```

## Primary Workflow Domains

### 1. Dataset Conversion Workflow (`DatasetWorkflow`)
- Manages multi-stage benchmark ingestion across hundreds of tasks.
- Employs heartbeat monitoring for long conversion loops.
- Checkpoints progress after every converted task, enabling resumable execution if a converter worker terminates prematurely.

### 2. Task Execution Workflow (`RunWorkflow`)
- Orchestrates individual trial execution across the Two-VM topology.
- Manages timeouts, heartbeats, and live status propagation.
- Coordinates artifact transfer between Phase 1 (Agent) and Phase 2 (Grader).

### 3. Multi-Task Run Groups & Campaigns (Ticket 154)
- Coordinates batch evaluations over large task sets (e.g. all 480 APEX tasks).
- Implements concurrency throttles to prevent exceeding provider API rate limits.
- Aggregates overall benchmark accuracy metrics (e.g., pass@1, cost per solve).

## Stage-Aware Retry Engine (PR 132 / Ticket 155)

The orchestration engine distinguishes execution failures across granular stages, applying tailored retry and error-handling policies (`packages/ge-core/src/ge_core/retry_policy.py`):

| Failure Type | Trigger Condition | Policy Action | Rationale |
|---|---|---|---|
| **Agent Syntax/Logic Failure** | Agent exits non-zero or produces incorrect solution | Proceed to Grading (Score: 0) | Agent errors are valid evaluation results, not infrastructure failures. |
| **Grader Transient Flake** | LLM judge rate limit (HTTP 429) or transient network error | Retry Grader Phase Only (Backoff) | Prevents re-running costly agent inference when only grading flaked. |
| **Infrastructure Crash** | Sandbox VM termination or network drop during execution | Retry Trial on Fresh Instance | Replaces faulty hardware with zero corruption of historical state. |
| **Manifest Digest Mismatch** | CAS blob corruption or missing task file | Abort Workflow (Fail Closed) | Integrity violations require immediate human/operator intervention. |

## Invariants and Guarantees

1. **Deterministic Workflow Logic**: Workflow definitions contain pure state transition logic; all network requests, database writes, and container launches occur inside Temporal Activities.
2. **Crash Resilience**: If any worker node fails mid-execution, Temporal migrates the workflow state to another healthy worker without data loss.
