---
type: adr
title: "ADR-0005: Temporal Workflow Engine for Long-Running Operations"
description: "Architectural Decision Record establishing Temporal as the primary workflow orchestration engine for asynchronous dataset conversion and distributed evaluation."
resource: "services/worker/src/ge_worker/workflows/job_workflow.py"
covers:
  - "services/worker/src/ge_worker/activities.py"
  - "services/orchestrator/src/ge_orchestrator/*.py"
  - "services/worker/src/ge_worker/workflows/*.py"
tags:
  - adr
  - temporal
  - workflows
  - orchestration
  - reliability
timestamp: "2026-10-02T19:36:02Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
verified:
  by: "codex/optional-runner-build-limits"
  at: "2026-10-04T18:29:12Z"
  method: "Optional daily build limits (2026-10-04): read only the added builder-limit passage against RunnerCloudBuildSettings and claim_build_budget. Three regression cases failed before the change; 188 focused admission, executor, activity and Cloud Build checks passed afterward. Default configuration permits a fourth distinct successful build; explicit count-only, runtime-only and combined limits still refuse exhaustion. No new cloud build, trial or whole-note verification is attested. Earlier: Preparation timers (2026-10-02): read the patched PREPARE branch and activity registration against this note. New histories use one-look activities plus workflow timers, while the recorded pre-patch history replays with job_prepare. Earlier: gRPC log noise (2026-09-30): ge_orchestrator/__init__.py gained the GRPC_VERBOSITY default only; the decision and its consequences are unchanged; re-read against __init__.py. Earlier: Temporal job execution (2026-09-25): resource moved from the deleted run_workflow.py stub to ge_worker/workflows/job_workflow.py and a 2026-09-25 implementation status added (job workflows, dispatcher admission, Schedules, lease loop deleted, self-hosted server); written against ge_worker/workflows/*.py, activities.py and schedules.py; the decision text is unchanged. Earlier: automated-schema-check"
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
- Requires operating a Temporal cluster or local Temporal development server (`mise run temporal`).
- Developers must adhere to Temporal determinism constraints within workflow code.

## Runner preparation waits — 2026-10-02

New job histories execute one `job_prepare_once` look and wait on a durable workflow timer when it returns a delay, releasing the activity slot between looks. The replay-safe `runner-preparation-single-look-v1` patch retains `job_prepare` for histories recorded before this change; both paths preserve row ownership and the preparation deadline.

**Superseded 2026-10-30 (#1300).** A job in the PREPARE phase takes one `job_prepare_wait` look. When the look reports the job still waiting, the workflow waits for a `wake` signal with no workflow timer between looks. Usually the activity arms the row's next due time and the dispatcher wakes the workflow. A job waiting on an active build, a runner image or a dataset's image publish, gets no due time: the build's awaiter wakes it when the build settles. A job held behind another job preparing the same image gets none either, and looks again when that job ends the hold. When preparation is done, the workflow goes straight on to the job's next phase. #1627 (2026-11-07) deleted `job_prepare`, `job_prepare_once` and the `runner-preparation-single-look-v1` patch once no open execution used them; see [live events](../architectures/live-events.md).

Runner publication uses a shared build slot and per-build deadlines. Optional daily
cost ceilings belong to the [builder configuration](../../infra/beast/runner-publications.md#build-admission-and-aggregate-limits), not evaluation-job admission.

## Implementation status — 2026-09-25

Evaluation jobs now run on Temporal. Each job row is driven by a `JobWorkflow`
in `ge_worker`, a `JobDispatcherWorkflow` owns admission under the
concurrent-VM cap, and housekeeping runs as Temporal Schedules; the PostgreSQL
lease loop and the unregistered `RunWorkflow` stub are deleted. The row stays
the read model and the state machine, so the workflow holds no scheduler state
of its own. The server is self-hosted on `ge-dev-pg`
([runbook](../runbooks/temporal-server.md)).

## Implementation status — 2026-09-05

The shipped orchestrator registers dataset publication and image workflows. Ordinary evaluation execution still uses the PostgreSQL worker queue. `RunWorkflow` exists but is not registered by that entrypoint. See the reconciled [orchestration architecture](../architectures/temporal-orchestration.md); the decision below is retained as history.

Skill2Env generation and validation registered their host images with the existing runner-preparation service. Build destination authorization read the registered operator image settings for that plugin. The job kept separate phase selections and used the existing JobWorkflow reservation; no new workflow or infrastructure was introduced. Skill2Env was removed on 2026-11-21 (#2571).
