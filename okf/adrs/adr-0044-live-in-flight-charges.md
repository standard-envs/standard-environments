---
type: adr
title: "ADR-0044: Live In-Flight Running Charges on Settings → Charges"
description: "Start times are recorded once in append-only compute_usage_starts, and triggers keep compute_usage_active, a table of open attempts that is never sent to a browser."
resource: "services/api/src/ge_api/db/tables/compute_usage.py"
tags:
  - adr
  - billing
  - compute-usage
  - organizations
timestamp: "2026-12-24T00:00:00Z"
status: stable
sources:
  - "services/api/migrations/versions/20261213_compute_usage_active.py"
  - "services/api/src/ge_api/db/tables/compute_usage.py"
  - "packages/ge-core/src/ge_core/ports/runner.py"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/client.py"
  - "services/worker/src/ge_worker/metering.py"
related:
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/adrs/adr-0039-compute-charges-post-to-ledger.md"
  - "okf/adrs/adr-0041-terminal-compute-usage-recovery.md"
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/rest-inventory.md"
depends_on:
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/architectures/compute-usage-metering.md"
links:
  - "https://linear.app/standard-environments/issue/STA-931"
  - "https://linear.app/standard-environments/issue/STA-66"
  - "https://linear.app/standard-environments/issue/STA-1559"
---

# ADR-0044: Live In-Flight Running Charges on Settings → Charges

## Status

Accepted (`STA-931`, parent `STA-66`). On 2026-12-24 (STA-1062) the formula, the API and the page
for running charges moved out of this repository, to the build that takes payments and owns that
code. This note keeps the part that code here follows; decisions 1 and 2 below are in use, and no
code here prices an open attempt. On 2026-12-24 (STA-1569) that build made Settings → Charges the
platform owner's page; an account's Settings → Usage shows no running charge.

## Date

2026-12-13

## Context

`compute_usage_attempts` fixes its rates at launch, but `running_at` was recorded only when an
attempt closed in `compute_usage_closes`. Nothing could tell how long an open attempt had run.

Two constraints shape the design:

1. **ADR-0020:** Non-admin browsers must never receive `cost_micros_per_second`, `charge_micros_per_second`, markup, `running_at`, machine type, or region over Zero or REST.
2. **Zero polling (`CLAUDE.md` Code rule 10):** Neither the browser nor a background worker may poll on a repeating timer.

## Decision

1. **Append-only `compute_usage_starts`:** Record `(attempt_id PK FK -> compute_usage_attempts ON DELETE RESTRICT, running_at, recorded_at)` once (`ON CONFLICT DO NOTHING`) when execution actually enters `RUNNING`, guarded by `compute_usage_append_only()`:
   - Batch trial phases emit starts from `GcpBatchRunner._write_handle` (`_phase_starts` -> `LaunchMeter.started` -> `JobUsageMeter.started` / `record_start`).
   - Cloud Run jobs (plugin runs on `cloud-run`, Task QA, trace conversions) and Batch plugin runs (`BatchPluginJobs`) call `record_cloud_run_start` from their `poll` activities (`plugin_runs.poll`, `task_qa.poll`, `trace_conversions.poll`) when `ExecutionState.RUNNING` carries Google's authoritative `view.start_time` (never recording launch time while queued).
   - **Shared recovery reconcile healing (`reconcile_remote_lanes`):** Both `WorkerService.mark_cloud_run_looks` (covering Cloud Run `Analysis`, `TaskQaSession`, `TraceGroup`, and `BatchPluginJobs` via `LaneJobs.executions`) and `WorkerService.mark_batch_looks` (covering Batch trials via `runner.batch_views` + `event_times`) reuse their already-fetched provider views to call batched fail-open `record_missing_starts()`, which joins `compute_usage_active WHERE running_at IS NULL` and bulk-inserts missing `compute_usage_starts` rows (`ON CONFLICT DO NOTHING`) with zero extra provider API calls and zero new polling timers. This heals Cloud Run cold starts where initial `poll` saw `start_time=None`, transient DB failures, and pre-migration running jobs.
   - **A Batch machine's time starts when Google begins billing it (2026-12-24, STA-1559):** `running_at` of a trial phase or a Batch plugin run is the end of the machine's create, its boot included, and no longer the moment Batch reports RUNNING, about a minute later. The close uses the same start. Reading the live machine's own start time was rejected, because it is gone once the machine is deleted, and Batch's SCHEDULED time was rejected, because it includes the wait for capacity. Which attempts and cases keep the RUNNING time is listed in [the metering note](../architectures/compute-usage-metering.md#when-a-batch-machines-time-starts).
2. **Server-only trigger-maintained `compute_usage_active`:** Never replicated to Zero. Holds only currently open attempts (`attempt_id PK`, `organization_id`, `user_id`, `feature`, `lane`, `subject_kind`, `subject_id`, `started_at`, `running_at`, `charge_micros_per_second`, `cost_micros_per_second`), indexed by `(organization_id)` and `(user_id)` for O(active runs) reads. Maintained atomically by `AFTER INSERT` row triggers on `compute_usage_attempts`, `compute_usage_starts` (updating `running_at` only while still active and null), and `compute_usage_closes` (deleting on close, covering live closes, terminal acks, ADR-0041 recovery, and backfills). The migration backfills open attempts atomically after installing the triggers.
3. **A build that shows running charges computes them on its server** from `compute_usage_active`
   and sends whole cents only, on an event or a press, never on a timer.

## Consequences

- No cost, rate or timestamp reaches a browser.
- An attempt leaves `compute_usage_active` when it closes, whatever closed it.
