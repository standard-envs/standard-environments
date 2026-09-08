---
type: architecture
title: "Temporal and Worker Orchestration"
description: "Current Temporal dataset workflows and the separate PostgreSQL evaluation-worker queue."
resource: "services/orchestrator/src/ge_orchestrator/main.py"
tags:
  - architecture
  - temporal
  - workflows
  - orchestration
  - distributed-systems
  - retry-policy
timestamp: "2026-09-06T03:35:10Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - ".notes/tickets/functional/cancelled/154-multi-task-run-groups.md"
verified:
  by: "claude/single-admission-validation"
  at: "2026-09-07T18:20:00Z"
  method: "source-inspection; runtime not re-executed; re-attested for PR 259 (dataset_activities.py cached-report reuse now refuses a pass report with no product metadata; no workflow or queue change) and for PR 255 (254-F), which changed dataset_activities.py's prepare/curate/publish internals (the admission report is now validated once and persisted for reuse) but registered no new workflow, changed no queue semantics, and changed no retry authority -- none of this page's subject matter; full detail in dataset-loading-pipeline.md's prepare row; re-attested for ticket 182 and 180/183 prior to this"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/runbooks/worker-loop.md"
depends_on:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
implements:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
covers:
  - "services/orchestrator/src/ge_orchestrator/*.py"
---

# Temporal and Worker Orchestration

## Implemented boundary (source checked 2026-09-05)

The orchestrator entrypoint registers `DatasetPublishWorkflow` and
`DatasetImagesWorkflow` on the configured dataset task queue. Temporal retains
workflow history; activities perform external work. Publication runs prepare,
convert, curate, publish, verify, replay, and cleanup, and refuses incomplete
curation. Image publication is a separate child workflow, with automatic launch
explicitly gated by `auto_publish_images` (default false).

Ordinary evaluation submissions use the PostgreSQL queue in
`services/worker/src/ge_worker/store.py`. Workers claim leases using
`FOR UPDATE SKIP LOCKED`, persist external runner handles, resume polling after
restart, and ingest results idempotently. The queue provides at-least-once
processing; it does not promise exactly-once execution.

`RunWorkflow` exists and has isolated workflow tests, but the shipped orchestrator
entrypoint does not register it. Its presence does not establish that ordinary
jobs or multi-task run groups run through Temporal. No `MultiTaskCampaignWorkflow`
is registered by that entrypoint.

## Run groups and retries

The API persists selected tasks, targets, logical attempt slots, and physical
execution lineage. The worker coordinates durable execution and bounded retry
reconciliation; Harbor remains the authority for numeric evaluation metrics.
Agent and verifier failures have different recovery paths. A valid low score is
not an infrastructure retry reason.

See [run submission](run-submission.md), [outcomes](run-outcome-classification.md),
and the [worker runbook](../runbooks/worker-loop.md) for the active execution path.

## Deployment and proof

This page records source wiring, not a new live Temporal or Batch acceptance.
[Dataset loading](dataset-loading-pipeline.md) carries the publication seam and
its dated observations. [Control-plane hosting](gcp-control-plane.md) records
which hosting slices have deployment evidence. Registering a new workflow,
changing queue ownership, or changing retry authority requires updating this page.
