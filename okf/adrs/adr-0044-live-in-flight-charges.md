---
type: adr
title: "ADR-0044: Live In-Flight Running Charges on Settings → Charges"
description: "Track billable start times in append-only compute_usage_starts, maintain server-only compute_usage_active via triggers, and compute live integer-cent in-flight charges on demand without polling or exposing rates."
resource: "services/api/src/ge_api/services/compute_charges.py"
tags:
  - adr
  - billing
  - compute-usage
  - organizations
timestamp: "2026-12-13T20:42:00Z"
status: stable
sources:
  - "services/api/migrations/versions/20261213_compute_usage_active.py"
  - "services/api/src/ge_api/db/tables/compute_usage.py"
  - "packages/ge-core/src/ge_core/metering/charges.py"
  - "packages/ge-core/src/ge_core/ports/runner.py"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "services/worker/src/ge_worker/metering.py"
  - "services/api/src/ge_api/services/compute_charges.py"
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
---

# ADR-0044: Live In-Flight Running Charges on Settings → Charges

## Status

Accepted (`STA-931`, parent `STA-66`). Implements Dave's 2026-12-13 ruling to calculate running charges as resources are being used.

Since STA-1061 slice 1.1 this repository has no Settings → Charges page or charges browser data files, so a public-only build shows no in-flight amounts. Since slice 1.7 it has no `/charges` route either. The tables, triggers, formula and `in_flight_charges()` below stay; decisions 4 and 5 record the API and page of a build that offers them.

## Date

2026-12-13

## Context

`compute_usage_attempts` fixes `charge_micros_per_second` at launch, but `running_at` was previously recorded only when an attempt closed in `compute_usage_closes`. As a result, `Settings → Charges` showed `$0.00` (or only prior finished phases) while a VM or Cloud Run execution ran.

Two constraints shape the design:

1. **ADR-0020:** Non-admin browsers must never receive `cost_micros_per_second`, `charge_micros_per_second`, markup, `running_at`, machine type, or region over Zero or REST.
2. **Zero polling (`CLAUDE.md` Code rule 10):** Neither the browser nor a background worker may poll on a repeating timer to tick live charges.

## Decision

1. **Append-only `compute_usage_starts`:** Record `(attempt_id PK FK -> compute_usage_attempts ON DELETE RESTRICT, running_at, recorded_at)` once (`ON CONFLICT DO NOTHING`) when execution actually enters `RUNNING`, guarded by `compute_usage_append_only()`:
   - Batch trial phases emit starts from `GcpBatchRunner._write_handle` (`_phase_starts` -> `LaunchMeter.started` -> `JobUsageMeter.started` / `record_start`).
   - Cloud Run jobs (plugin runs on `cloud-run`, Task QA, trace conversions) and Batch plugin runs (`BatchPluginJobs`) call `record_cloud_run_start` from their `poll` activities (`plugin_runs.poll`, `task_qa.poll`, `trace_conversions.poll`) when `ExecutionState.RUNNING` carries Google's authoritative `view.start_time` (never recording launch time while queued).
   - **Shared recovery reconcile healing (`reconcile_remote_lanes`):** Both `WorkerService.mark_cloud_run_looks` (covering Cloud Run `Analysis`, `TaskQaSession`, `TraceGroup`, and `BatchPluginJobs` via `LaneJobs.executions`) and `WorkerService.mark_batch_looks` (covering Batch trials via `runner.batch_views` + `event_times`) reuse their already-fetched provider views to call batched fail-open `record_missing_starts()`, which joins `compute_usage_active WHERE running_at IS NULL` and bulk-inserts missing `compute_usage_starts` rows (`ON CONFLICT DO NOTHING`) with zero extra provider API calls and zero new polling timers. This heals Cloud Run cold starts where initial `poll` saw `start_time=None`, transient DB failures, and pre-migration running jobs.
2. **Server-only trigger-maintained `compute_usage_active`:** Never replicated to Zero. Holds only currently open attempts (`attempt_id PK`, `organization_id`, `user_id`, `feature`, `lane`, `subject_kind`, `subject_id`, `started_at`, `running_at`, `charge_micros_per_second`, `cost_micros_per_second`), indexed by `(organization_id)` and `(user_id)` for O(active runs) reads. Maintained atomically by `AFTER INSERT` row triggers on `compute_usage_attempts`, `compute_usage_starts` (updating `running_at` only while still active and null), and `compute_usage_closes` (deleting on close, covering live closes, terminal acks, ADR-0041 recovery, and backfills). The migration backfills open attempts atomically after installing the triggers.
3. **Shared pure formula (`running_charge_cents`):** Reuses `estimate_from_rate` in `packages/ge-core/src/ge_core/metering/charges.py`. Queued attempts (`running_at IS NULL`), unpriced attempts, and launches before `CHARGES_FROM` return `0`. Once running, Compute Engine's 60-second minimum (`SERVICE_MINIMUM_SECONDS`) applies immediately so closing at `now` matches with no jump.
4. **ADR-0020-safe API (`GET /charges/in-flight` + REST parity):** `in_flight_charges()` computes whole integer cents server-side as of `now` and returns only `as_of`, `total_in_flight_cents`, `by_feature_cents`, `by_person_cents` (org owners only), and `by_run` (keyed by month, org, user, feature, subject). `GET /charges/in-flight` enforces `_check_owner` when `organization_id` is supplied and optionally filters by Pacific `BILL_DAY` `month`. `GET /charges`, `GET /organizations/{id}/charges`, and `GET /charges/runs` populate `in_flight_cents: int = 0` whenever persisted charge rows are present.
5. **Event-driven, zero-polling UI:** `useInFlightCharges` skips fetching entirely when `total.running === 0`. When `total.running > 0`, it fetches on mount, scope/month switch, Zero `running`/`runs`/`chargeCents` transitions, and an explicit **Refresh** button — with `refetchInterval: false` and zero timers. `Settings → Charges` displays `In flight` amounts in `Monthly total`, `Kinds of work`, `People`, and `Running` rows of `Runs`.

## Consequences

- `compute_charge_totals` and `compute_charges` stay unchanged in PostgreSQL and Zero; no cost, rate, or timestamp ever reaches a browser.
- Preempted attempts still close as `Payer.PLATFORM` (`$0` settled) and vanish from `compute_usage_active` on close.
- Phase 3 PR 4 can subtract `in_flight_charges()` from settled ledger balances once `STA-920` merges.
