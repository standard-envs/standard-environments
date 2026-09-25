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
timestamp: "2026-09-25T22:00:00Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - ".notes/tickets/functional/cancelled/154-multi-task-run-groups.md"
verified:
  by: "controller"
  at: "2026-09-25T22:00:00Z"
  method: "Invite friends (2026-09-25): read against dataset_activities.py; test_dataset_activities green. Earlier: PR303 main-conflict integration: mechanical Ruff line wrapping in API settings and dataset activities preserves identical Python ASTs; import sorting only in the dataset import test. Ruff passes. Prior evidence: Merged main 8265a1bd network/auth controls into the source review follow-up. Preserved immutable approvals, isolated BuildKit networking, scoped token renewal, and protocol fences; classified network/client initialization and later-recipe token failures as infrastructure and journaled network cleanup completion. Validation passed 541 focused source/runner/token/API tests and 2 group-retry regressions; 17 Docker/Harbor tests were deselected. Ruff and mypy passed. The prior controller gate at 89adadfb passed 6009 Python tests with 3 skipped. No new live Docker, cloud deployment, or production backfill is claimed."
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
Source builder creation and bootstrap failures use `task_image_build_setup_failed`,
registered as `SANDBOX_STARTUP_LOSS` for both agent and grader stages. The existing
retry count, spend ceiling, credential identity, and execution lineage bound these
replacements. Recipe failures remain non-retryable. Ordinary evaluation retries
continue through the PostgreSQL worker; no Temporal workflow registration changes.

See [run submission](run-submission.md), [outcomes](run-outcome-classification.md),
and the [worker runbook](../runbooks/worker-loop.md) for the active execution path.

## Deployment and proof

This page records source wiring, not a new live Temporal or Batch acceptance.
[Dataset loading](dataset-loading-pipeline.md) carries the publication seam and
its dated observations. [Control-plane hosting](gcp-control-plane.md) records
which hosting slices have deployment evidence. Registering a new workflow,
changing queue ownership, or changing retry authority requires updating this page.
