---
type: architecture
title: "Compute usage metering"
description: "Append-only books that record every platform-paid compute attempt before its machine starts, close it once, and name who pays."
resource: "packages/ge-core/src/ge_core/metering/payer.py"
status: draft
tags: [architecture, billing, compute-usage, gcp-batch, cloud-run]
sources:
  - ".notes/plans/2026-10-17-1820-feat-compute-usage-metering-plan.md"
  - ".notes/plans/probes/2026-10-17-usage-billing/2026-10-18-cost-class-lines.txt"
  - ".notes/plans/probes/2026-10-17-usage-billing/2026-10-18-sku-units-by-region.txt"
  - "okf/architectures/lane-contract.md"
  - "okf/architectures/gcp-control-plane.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/metering/__init__.py"
  - "packages/ge-core/src/ge_core/metering/cost_classes.py"
  - "packages/ge-core/src/ge_core/metering/payer.py"
  - "packages/ge-core/src/ge_core/metering/pricing.py"
  - "packages/ge-core/src/ge_core/metering/shapes.py"
  - "packages/ge-core/src/ge_core/metering/usage.py"
  - "packages/ge-core/src/ge_core/adapters/cloud_run_jobs.py"
  - "packages/ge-core/tests/fixtures/cloud_run_jobs/get-plugin-run-final.json"
  - "packages/ge-core/tests/fixtures/cloud_run_jobs/job-get.json"
  - "packages/ge-core/tests/test_cloud_run_jobs.py"
  - "packages/ge-core/tests/test_gcp_batch_metering.py"
  - "packages/ge-core/tests/test_metering_pricing.py"
  - "packages/ge-core/tests/test_metering_registries.py"
  - "services/api/migrations/versions/20261018_compute_usage_books.py"
  - "services/api/src/ge_api/db/tables/compute_usage.py"
  - "services/api/tests/test_compute_usage_books.py"
  - "services/worker/src/ge_worker/metering.py"
  - "services/worker/tests/test_compute_metering_batch.py"
---

# Compute usage metering

Users bring their own model keys, so the platform's own cost is compute. These books
record every compute attempt the platform pays for, before its machine starts, and
close it once with who pays. Nothing is charged yet: amounts post to `user:<id>` and
`platform:compute`, the account names `ledger_entries` uses, so a later wallet or
starting credit reads them without a change to the records.

## The books

Seven append-only tables (`services/api/src/ge_api/db/tables/compute_usage.py`), each
refusing `UPDATE` and `DELETE` through `compute_usage_append_only()`, with soft
references only, so a deleted job, analysis or user keeps its usage (R20):

- `compute_usage_attempts`, written before the machine starts; one per Batch job
  (`batch_job_id`, `ge-<job>-<phase>[-rN]`), per plugin run (`plugin_run:<id>`) and per
  Task QA generation (`task_qa:<session>:<generation>`).
- `compute_usage_closes`, written once when the attempt stops, carrying the outcome,
  the payer and the payer rule's version.
- `compute_usage_amounts`: estimate, billed, allocated and adjustment, in whole cents.
- `compute_bill_lines`: the export summed per import key, in micro-dollars, so a
  month's lines sum to the invoice exactly.
- `compute_prices`, `compute_markups` (2.0 from 2026-08-01) and `compute_month_closes`.

An estimate (`pricing.py`) prices each billable part of an attempt's shape (cores,
RAM, boot disk, GPUs, Cloud Run CPU and memory) at the newest `compute_prices` row in
effect when it started; a part with no row leaves the attempt unpriced, never partly
priced. `INSTANCE_SKU`, `ACCELERATOR_SKU` and `CLOUD_RUN_SKU` name those SKUs once,
for the estimate and for deciding which SKUs' prices are worth learning.

## Recording launches

VM runners implement the record-only `RunnerLaunchMetering` port
(`packages/ge-core/src/ge_core/ports/runner.py`). The worker binds one meter in place
(`use_launch_meter`), never by copying the runner, because the image probe caches key
on the runner object. `LaneSpec.meters_compute` makes every shared VM lane implement
it, so the next lane is a registry row, not a forgotten hook. The Batch runner closes a
succeeded phase or a replaced placement attempt itself; every other open attempt is
closed at the worker's terminal ack from the runner's phase report, or as never
started. Cloud Run executions record the job template's shape (read with `jobs.get`)
before `:run` and close from the execution's own start and completion; the Task QA
close runs inside the finish guard, so a books error never skips the secret delete.
A failed record (a template read error, a database error) is logged and the launch
goes ahead, since the books never refuse a run; a failed Cloud Run close is logged the
same way and leaves the attempt open until the backfill is rerun.

A lane that keeps a phase report but names no phase for an attempt means that attempt
never started. A lane with no report falls back to launch-to-terminal time, marked
`launch_to_terminal`. If the report cannot be read at the ack, the attempt is left
open. Some terminal paths skip the ack: a launch that runs out of attempts in
`store.nack`, `fail_pending`, `fail_unstarted_launch`. For those,
`close_terminal_attempts` closes every open attempt of a finished job at the job's
`finished_at`. A report still unreadable there falls back as above, marked
`report_unavailable` too.

## Who pays

`packages/ge-core/src/ge_core/metering/payer.py` maps an outcome to a payer:
completed, failed and cancelled are the user's, preempted and never-started the
platform's. A failure reason is read through `RETRY_POLICY_REGISTRY`: platform error
kinds and `PLATFORM_FAILURE_REASONS` (stale runner image, missing runner code, GPU
shape gap, the worker's own result processing) are the platform's; anything unknown is
the user's. An attempt with no user is the platform's. Reservation holds and Cloud
Build are platform lines.
