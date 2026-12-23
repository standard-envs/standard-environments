---
type: architecture
title: "Compute usage metering"
description: "Append-only books that record every platform-paid compute attempt, price it, tie it to Google's bill, and close each month against the invoice."
resource: "packages/ge-core/src/ge_core/metering/payer.py"
status: draft
tags: [architecture, billing, compute-usage, gcp-batch, cloud-run]
sources:
  - "okf/architectures/lane-contract.md"
  - "okf/architectures/gcp-control-plane.md"
depends_on: []
covers:
  - "infra/control-plane/dev/tests/org_spend_threshold.tftest.hcl"
  - "packages/ge-core/src/ge_core/metering/__init__.py"
  - "packages/ge-core/src/ge_core/metering/charges.py"
  - "packages/ge-core/src/ge_core/metering/cost_classes.py"
  - "packages/ge-core/src/ge_core/metering/payer.py"
  - "packages/ge-core/src/ge_core/metering/pricing.py"
  - "packages/ge-core/src/ge_core/metering/shapes.py"
  - "packages/ge-core/src/ge_core/metering/transfer.py"
  - "packages/ge-core/src/ge_core/metering/usage.py"
  - "packages/ge-core/src/ge_core/adapters/billing_export.py"
  - "packages/ge-core/src/ge_core/adapters/google_rest.py"
  - "packages/ge-core/src/ge_core/adapters/price_catalog.py"
  - "services/api/src/ge_api/services/launch_records.py"
  - "services/worker/src/ge_worker/cost_jumps.py"
  - "services/worker/src/ge_worker/refinement_ends.py"
  - "packages/ge-core/src/ge_core/adapters/cloud_run_jobs.py"
  - "packages/ge-core/tests/fixtures/billing_export/query-first-page.json"
  - "packages/ge-core/tests/fixtures/billing_export/query-last-page.json"
  - "packages/ge-core/tests/fixtures/cloud_run_jobs/get-plugin-run-final.json"
  - "packages/ge-core/tests/fixtures/cloud_run_jobs/job-get.json"
  - "packages/ge-core/tests/test_billing_export_adapter.py"
  - "packages/ge-core/tests/test_cloud_run_jobs.py"
  - "packages/ge-core/tests/test_gcp_batch_metering.py"
  - "packages/ge-core/tests/test_metering_charges.py"
  - "packages/ge-core/tests/test_metering_pricing.py"
  - "packages/ge-core/tests/test_metering_registries.py"
  - "packages/ge-core/tests/test_price_catalog.py"
  - "packages/ge-core/tests/test_transfer_pricing.py"
  - "services/api/migrations/versions/20261018_compute_usage_books.py"
  - "services/api/migrations/versions/20261114_compute_usage_stored_reads.py"
  - "services/api/migrations/versions/20261201_compute_usage_launch_rates.py"
  - "services/api/migrations/versions/20261201_compute_prices_source.py"
  - "services/api/migrations/versions/20261202_compute_usage_month_views.py"
  - "services/api/migrations/versions/20261203_compute_usage_attempt_views.py"
  - "services/api/migrations/versions/20261207_compute_markup_125.py"
  - "services/api/migrations/versions/20261208_compute_charges.py"
  - "services/api/migrations/versions/20261213_compute_spend_alerts.py"
  - "services/api/migrations/versions/20261212_usage_close_marks.py"
  - "services/api/migrations/versions/20261212_usage_close_backfill.py"
  - "services/api/migrations/versions/20261213_usage_close_pending_stats.py"
  - "services/api/migrations/versions/20261213_compute_usage_attempt_sort_indexes.py"
  - "services/api/migrations/versions/20261213_compute_usage_active.py"
  - "services/api/migrations/versions/20261214_transfer_metering.py"
  - "services/api/migrations/versions/20261215_stripe_transfer_deliveries.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "services/api/src/ge_api/db/tables/__init__.py"
  - "services/api/src/ge_api/db/tables/compute_usage.py"
  - "services/api/src/ge_api/db/tables/stripe_billing.py"
  - "services/api/src/ge_api/routers/charges.py"
  - "services/api/src/ge_api/routers/compute_usage.py"
  - "services/api/src/ge_api/services/compute_accounting.py"
  - "services/api/src/ge_api/services/compute_charges.py"
  - "services/api/src/ge_api/services/compute_usage.py"
  - "services/api/src/ge_api/services/compute_usage_projection.py"
  - "services/api/src/ge_api/services/compute_usage_stored.py"
  - "services/api/src/ge_api/services/transfer_accounting.py"
  - "services/api/src/ge_api/services/transfer_metering.py"
  - "services/api/tests/test_compute_charges.py"
  - "services/api/tests/test_compute_usage_active_migration.py"
  - "services/api/tests/test_compute_usage_api.py"
  - "services/api/tests/test_compute_usage_projection.py"
  - "services/api/tests/test_compute_usage_stored.py"
  - "services/api/tests/test_compute_usage_view_rebuild.py"
  - "services/api/tests/test_transfer_accounting.py"
  - "services/api/tests/test_transfer_metering.py"
  - "services/api/tests/test_transfer_metering_migration.py"
  - "services/api/tests/test_stripe_transfer_delivery_migration.py"
  - "services/worker/src/ge_worker/billing_job.py"
  - "services/worker/src/ge_worker/billing_sync.py"
  - "services/worker/src/ge_worker/lost_launches.py"
  - "services/worker/src/ge_worker/metering.py"
  - "services/worker/src/ge_worker/price_catalog.py"
  - "services/worker/src/ge_worker/usage_allocate.py"
  - "services/worker/src/ge_worker/usage_backfill.py"
  - "services/worker/tests/test_billing_sync.py"
  - "services/worker/tests/test_compute_metering_batch.py"
  - "services/worker/tests/test_metering_shadow_charges.py"
  - "services/worker/tests/test_price_catalog_sync.py"
  - "services/worker/tests/test_usage_allocate.py"
  - "services/worker/tests/test_usage_backfill.py"
  - "infra/control-plane/dev/billing_export.tf"
  - "infra/control-plane/dev/billing_job.tf"
  - "infra/control-plane/dev/main.tf"
  - "infra/control-plane/dev/tests/billing_export.tftest.hcl"
  - "infra/control-plane/dev/tests/billing_job.tftest.hcl"
  - "infra/control-plane/dev/tests/main_vm.tftest.hcl"
  - "web/src/app/(app)/settings/compute-usage.tsx"
  - "web/src/app/(app)/settings/compute-usage.test.tsx"
  - "web/src/lib/compute-feature-label.ts"
  - "web/src/lib/compute-feature-label.test.ts"
  - "web/src/data/charges-client.ts"
  - "web/src/data/charges-hooks.ts"
  - "web/src/data/charges-hooks.test.tsx"
  - "web/src/app/(app)/settings/charges.tsx"
  - "web/src/app/(app)/settings/charges.test.tsx"
  - "web/src/data/compute-usage-client.ts"
  - "web/src/data/compute-usage-client.test.ts"
  - "web/src/data/compute-usage-hooks.ts"
  - "web/src/data/compute-usage-stored.ts"
  - "web/src/data/compute-usage-stored.test.ts"
  - "web/src/data/compute-usage-parity.test.tsx"
  - "web/src/data/__fixtures__/compute-usage-parity.json"
---

# Compute usage metering

Users bring their own model keys, so the platform's own cost is compute. These books
record every compute attempt the platform pays for, give it three numbers, and tie
the month to Google's invoice. No payment is taken: cost amounts post to `organization:<id>`
(falling back to `user:<id>` when an attempt has no `organization_id`) and
`platform:compute`, the account names `ledger_entries` uses, so a later wallet or
starting credit reads them without a change to the records. Because
`compute_usage_amounts` is append-only, rows written before STA-65 PR C keep their
`user:<id>` account while rows written after deploy (including later `billed` or
`allocated` rows for a pre-deploy attempt) post to `organization:<id>`; current
month rollups only distinguish `platform:compute` from non-platform accounts.

## The books

Ten append-only tables (`services/api/src/ge_api/db/tables/compute_usage.py`), each
refusing `UPDATE` and `DELETE` through `compute_usage_append_only()`, with soft
references only, so a deleted job, analysis or user keeps its usage (R20):

- `compute_usage_attempts`, written before the machine starts; one per Batch job
  (`batch_job_id`, `ge-<job>-<phase>[-rN]`), per plugin run (`plugin_run:<id>` on Cloud Run;
  a Batch plugin run's own job id, `ge-plugin-batch-<hex>`, since Batch labels its VM
  `batch-job-id` with it and its bill lines match on that, `plugin_run_attempt_key`; a
  Batch create that fails leaves no job, so finish, finding none by that id, closes every
  open attempt filed under that analysis as never started) and per
  conversation generation (`task_qa:<session>:<generation>`), whose feature is the session's
  plugin (`conversation_feature`), so Task QA stays `task_qa`. Since 2026-12-03
  (`20261203_organizations_launch_cols.py`, STA-65 PR B), each attempt also carries a
  soft-referenced `organization_id` (`TEXT`, indexed with `started_at`, no FK) beside
  `user_id`, populated on insert by `trg_compute_usage_attempts_fill_organization`
  (`attempt_organization(NEW.subject_kind, NEW.subject_id, NEW.user_id)::text` when
  `NEW.organization_id IS NULL AND NEW.user_id IS NOT NULL`, copying the parent
  `job_submissions`, `analyses`, `task_qa_sessions` or `trace_groups` `organization_id`
  first and falling back to `launch_organization(NEW.user_id)`); since STA-950 the Task QA
  and trace conversion recorders also pass the organization their row was admitted under;
  the migration backfilled historical attempts by disabling and re-enabling
  `trg_compute_usage_attempts_append_only` inside the same transaction.
- `compute_usage_starts` (since 2026-12-13, STA-931, [ADR-0044](../adrs/adr-0044-live-in-flight-charges.md)), written once (`ON CONFLICT DO NOTHING`) when an open attempt enters its billable running state (`running_at`). Batch trial phases emit starts from `GcpBatchRunner._write_handle` (`_phase_starts` -> `LaunchMeter.started` -> `JobUsageMeter.started` / `record_start`); Cloud Run jobs and Batch plugin runs (`BatchPluginJobs`) call `record_cloud_run_start` from their `poll` activities (`plugin_runs.poll`, `task_qa.poll`, `trace_conversions.poll`) once `ExecutionState.RUNNING` carries `view.start_time`. To heal Cloud Run cold starts (initial `poll` before `start_time`), transient DB errors, and pre-migration running jobs without new timers or provider API calls, both `mark_cloud_run_looks` and `mark_batch_looks` in `reconcile_remote_lanes` pass still-running views to batched fail-open `record_missing_starts()` (joining `compute_usage_active WHERE running_at IS NULL`).
- `compute_usage_closes`, written once when the attempt stops, carrying the outcome,
  the payer and the payer rule's version.
- `compute_usage_measurements` (since 2026-11-01), written with the close of an attempt
  its lane measured: the largest trial's peak memory and cores, the VM's peak memory,
  out-of-memory kills and whether they were watched, verifier timeouts, the disk's highest
  use and any lowered container limits, keyed by the job's one task digest, agent and
  model (`graded_identity`); a regrade, which carries no agent, takes its source agent
  job's (`source_agent_job_id`), and a job of several agents or none is NULL.
- `compute_usage_amounts`: estimate, billed, allocated and adjustment, in whole cents.
- `compute_bill_lines`: the export summed per import key, in micro-dollars, so a
  month's lines sum to the invoice exactly.
- `compute_prices` (tagged by `source`: `bill_export` or `catalog`), `compute_markups` (2.0 from 2026-08-01, 1.25 from 2026-12-08) and `compute_month_closes`.
- `transfer_usage_events` (since 2026-12-14, STA-957, [ADR-0048](../adrs/adr-0048-per-user-transfer-metering.md)), recording per-user/org transfer events (`task_pull`, `harness_pull`, `mcp_pull`, `artifact_download`, `vm_transfer`, `task_push`, `trace_push`) with exact `bytes` and `Numeric` micro-dollar cost/charge (`cost_micros_per_gib`, `charge_micros_per_gib`, `cost_micros`, `charge_micros`) plus optional unique `event_key` for idempotency. An `AFTER INSERT` statement trigger appends affected Pacific `YYYY-MM` months into `compute_usage_view_asks`. Its mutable companion `transfer_ledger_watermarks(organization_id, unposted_micros, updated_at)` accumulates sub-cent micro-dollars per enrolled organization and settles whole-cent `transfer_charge` ledger debits (`organization:<id>` -> `platform:transfer`) atomically in `record_transfer_event` (`services/api/src/ge_api/services/transfer_metering.py`), also enqueuing `stripe_usage_deliveries` (`attempt_id = NULL`, `transfer_event_id = event_id`, `identifier = ge:transfer:{event_id}`) and sending `queue:stripe-usage` when `stripe_usage_from` covers `occurred_at` (STA-983). `MeteredStreamingResponse` and `MeteredResponse` wrap ASGI `send` to count exact transmitted body bytes on non-`HEAD` 2xx responses and record once in a shielded `finally:` session.

Pass `transfer_accounting=` to `ge_api.main.create_app`, `ge_api.cli.main` and
`ge_worker.main.main` to register a `TransferAccounting` writer (STA-1050).
`record_transfer_event` rejects negative counts, uses the supplied occurrence
time or the current UTC time and passes it with the session, `TransferMeta`
and byte count to the writer. The writer returns `RecordedTransfer` and owns
the event and settlement described above. A writer error does not trigger a
second recording attempt. Downloads log recording failures and uploads catch
SQLAlchemy errors inside the upload transaction.
Without a writer, transfer pricing uses `public_markup` on the Pacific event
date for priced egress and NAT, independent of the compute policy.

STA-958 records local upload and download traffic in that book. The owner transfer
reconciliation includes zero-cost ingress for accepted task, harness, skill overlay and
trace uploads, and for each live workflow session when it first ends (STA-1139), under
the same `TRACE_PUSH` member as a trace upload. `LocalTransfer` assigns the stored feature and subject pair before the
recorder writes each event. User-visible Charges includes the paid download features.

For each saved workflow manifest or ATIF request (STA-1279), `paid_download` checks the
reader's prepaid credit before storage opens. A refusal returns 402. The response meters
bytes sent to the reader under `artifact_download` for the organization returned by that
check. The `upload_session` subject holds the workflow run ID.

`TRANSFER_SKU` classifies the documented Cloud Storage within-zone and cross-zone
transfer SKUs, Artifact Registry inter-region SKUs and Cloud NAT processing SKUs by
route. Cloud NAT processing matches the verified global `Networking Cloud Nat Data
Processing` prefix first and keeps the legacy `NAT Gateway: Data processing charge`
alias; gateway uptime, NAT IP and Private NAT SKUs stay unpriced. Transfer rate lookup
uses only rows classified to the requested kind, leaving missing prices unpriced;
for each matched prefix and region, Catalog prices take precedence over bill-export
prices. This registry does not assign
routes to VM measurements; that wiring is separate.

An estimate (`pricing.py`) prices each billable part of an attempt's shape (cores,
RAM, boot disk, GPUs, Cloud Run CPU and memory) at the newest `compute_prices` row in
effect when it started (`rate_micros`), choosing by `PRICE_SOURCE_PRECEDENCE`
(`catalog` before `bill_export` since 2026-12-04, STA-66: a `catalog` row (Google's list price) prices its
part even when a `bill_export` row is newer, and `bill_export` rows price SKUs the list lacks); a part with no row leaves the attempt unpriced, never partly
priced, except the public address (next paragraph).

A Batch VM launched with a public address adds one more part, priced under `ADDRESS_SKU`
("External IP Charge on a Standard VM", $0.005 an hour) or `SPOT_ADDRESS_SKU` ("External IP
Charge on a Spot Preemptible VM", $0.0025). `GcpBatchSettings.external_ip` sets `external_ip` on a
Batch trial's job request and `BatchPluginShape.external_ip` sets it on a plugin run; it reaches
`AttemptShape` through `LaunchRecord` or `JobShape`, then `Launch` (STA-66). A Batch job is one task
on one VM (`task_count=1`), so each attempt is charged one address for its whole run.

The Catalog lists both SKUs for the region `global` (read 2026-12-08), so the address part carries
`GLOBAL_REGION` and every other part keeps its shape's region. `_launch_rates`
(`services/api/src/ge_api/services/launch_records.py`) loads the `global`
rows only for a launch with an address, and then keeps the newest row per SKU, source and region.
`part_of` names the two SKUs `address`, so the daily sync and the bill export learn their prices.
The export's `location.region` is a VM region or null, so `_refresh_prices` stores an `address`
SKU under `GLOBAL_REGION`: the bill export then prices the address when the Catalog row is absent.
The Catalog lists one price for `global`, so a day's lines from every region blend into that price.

The address is the one optional part. With no price row the attempt is priced without it, and a
missing core, RAM, disk or GPU price still leaves it unpriced. The estimate charges the list price
from the first hour and does not pass on the Catalog's 744 free hours a month. Left out, each with
its reason: Cloud Run lanes (no VM), review runners (platform cost class, not attempts),
`usage_backfill` history (no record of an address), and `write_estimates` for attempts priced late
(the attempt row has no address column).

`SERVICE_MINIMUM_SECONDS` applies Compute Engine's 60-second minimum to any attempt that ran (`seconds > 0`), while `never_started` (0 s) stays 0 and Cloud Run bills exact seconds (`billable_seconds`, `estimate_from_rate`). `INSTANCE_SKU`, `ACCELERATOR_SKU` and `CLOUD_RUN_SKU` name those SKUs once,
for the estimate and for deciding which SKUs' prices are worth learning.
`FAMILY_SKU["a2"]` is `A2`, so an `a2-ultragpu-Ng` attempt prices `A2 Instance Core`, `A2 Instance Ram` and, through `GPU_SKU`, `Nvidia Tesla A100 80GB GPU`, and an `a2-highgpu-Ng` attempt prices the same core and RAM SKUs with `Nvidia Tesla A100 GPU`. `machine_shape` reads both from `gpus._NAMED_SIZES`: 12 vCPUs per GPU, with 170 GiB (`a2-ultragpu`) or 85 GiB (`a2-highgpu`) per GPU. A prefix the bill does not use leaves the attempt unpriced. The 2026-10-18 probe names n1 and g2 only.
A shared-core custom VM (`e2-custom-micro-<MB>`, `-small-` or `-medium-`) shows its guest 2 vCPUs, which `machine_shape` reads with the named memory, but Google bills 0.25, 0.5 or 1: `SHARED_CORE_CUSTOM_BILLED` (`gcp_batch/machine_types.py`) gives `_parts` and `part_uses` that core quantity at the `E2 Custom` SKUs, whatever count the attempt's row holds (a row with none stays unpriced) (Google's general-purpose VM pricing page, read 2026-12-22).

## Recording launches

VM runners implement the record-only `RunnerLaunchMetering` port
(`packages/ge-core/src/ge_core/ports/runner.py`). The worker binds one meter in place
(`use_launch_meter`), never by copying the runner. `LaneSpec.meters_compute` makes every shared VM lane implement
it, so the next lane is a registry row, not a forgotten hook. The Batch runner closes a
succeeded phase or a replaced placement attempt itself; every other open attempt is
closed at the worker's terminal ack from the runner's phase report, or as never
started. Cloud Run executions record the job template's shape (read with `jobs.get`)
before `:run` and close from the execution's own start and completion. Each `:run` also
carries its attempt key, and only the key, in the env var `GE_USAGE_ATTEMPT` (`ATTEMPT_ENV`),
so an execution whose worker died after `:run` but before the lane wrote its handle can still
be named. The launch recorder (`cloud_run_recorder`) answers its key even when the
usage write raises (STA-505), because a commit whose reply was lost may still have
succeeded. A marker with no row is never looked up. When neither the workflow nor the
row holds a handle, the trace, plugin-run and
Task QA finishes call `launched_execution` (`lost_launches.py`), which asks the lane about
the subject's open attempts, newest first, by attempt key alone. Each lane looks only in this deployment's region,
the only one its `get` and `cancel` accept, so after a region move a launch left in the
former region is not recovered, as before STA-456. The Cloud Run lane reads the job's
execution listing to its end (STA-505). Cloud Run does not set `createTime` in
happens-before order, so an execution can carry a time before the attempt's `started_at`,
and stopping there could miss it. A Batch plugin run reads the job its attempt key names.
A found execution is cancelled, confirmed stopped and closed from its own
times. A lookup that fails (the lane or the database refuses it) is logged and returns
nothing, so finish still deletes the secret, files the result and closes the attempt as never
started. Until 2026-12-05 (STA-456), such an execution ran until its timeout and its attempt
closed as never started. A plugin on the
`gcpbatch` lane (`BatchPluginJobs`) records its job with lane `gcpbatch`, its machine type
and boot disk, so pricing reads its cores and RAM from the machine type and the Compute
Engine allocation counts it; until 2026-11-11 it was recorded as Cloud Run with no shape
and got no estimate. The Task QA
close runs inside the finish guard, so a books error never skips the secret delete.
A failed record (a template read error, a database error) is logged and the launch
goes ahead, since the books never refuse a run; a failed Cloud Run close is logged the
same way and leaves the attempt open; Task QA backfill can close it when the
generation has a broker heartbeat. A missed Batch record shows up as an
unmatched bill line, and a missed Cloud Run record on the Cloud Run by day view.

A refinement job (STA-1415, [ADR-0092](../adrs/adr-0092-refinement-job-admission.md)) runs on a
Batch VM that another service creates. The API writes its attempt when it admits the job
(`refinement_jobs.record_machine`), keyed by the Batch job's id, with feature
`workflow_refinement`, lane `gcpbatch`, provisioning `STANDARD` and the round as subject; a
failed write is logged and the job goes ahead. The worker writes the start and the close
(`ge_worker.refinement_ends`): `RefinementEnds.settle_named` for the jobs Batch's messages name,
and `settle_open`, the reconcile's `refinement_close` step, for every admitted job without a
close, which also writes an attempt that admission could not. Both read the job from Batch and
take its times from its own events. When no event has the start, the attempt's own is taken;
when none has the end, the job's last update.
A machine Google lost (exit code 50001, 50002, 50003 or 50006), and a job Batch no longer has,
close as `preempted`; one that never ran as `never_started`.

A deployment may bind a `ComputeAccounting` policy through
`ge_api.main.create_app(compute_accounting=...)`,
`ge_worker.main.main/run/serve(compute_accounting=...)` and
`ge_api.cli.main(compute_accounting=...)` (`ge_api.services.compute_accounting`,
STA-1049). With one bound, `_launch_rates` asks it for the cost and marked-up charge
rates at the pricing instant (`rates_at` or `started_at`), `record_close` stores its payer decision and rule version
and asks `record_close_accounting` for the winning close's estimate and ledger/Stripe
writes, `current_markup` asks it for the compute markup row, and run-group retries
read its payer. The compute policy returns `(None, None)` for an unpriced shape.
With no compute policy
bound, the public pricing, markup, payer and close-accounting functions run unchanged.
Public reconciliation and backfill (`write_estimates`, the billing job) stay outside
this seam until STA-1049-PRIVATE replaces them.

A close carries what the attempt used when its lane measured it. `record_launch` fixes
`cost_micros_per_second` and `charge_micros_per_second` (exact `Numeric` micro-dollars per second,
from `compute_prices` and `compute_markups` on the launch's bill day; both stay NULL when unpriced,
and `charge_micros_per_second` stays NULL if no markup row is in effect then, with no backfill by a
later markup because attempts are append-only) on the `compute_usage_attempts` row, so a mid-run
price change never reprices a running attempt. A launch may name optional `rates_at` to read its
rates at that instant instead of `started_at`; its running window still starts at `started_at`. An
attempt with no stored rate that `write_estimates` prices later uses `started_at`'s bill day. When
`record_close` closes an attempt that carries a stored rate, it appends its pre-markup `estimate`
row to `compute_usage_amounts` in the same transaction (booked to the first open month, without
reading `compute_prices`, `price_ids` left NULL), which immediately wakes `queue:compute-usage` to
refresh `compute_usage_attempt_numbers`. The Batch runner reads
each phase's `usage.json` with its `done.json` (`two-vm-gcp-batch.md`), and the phase's
ending or its phase-report record hands it to `record_close`, which appends the
measurement row in the same transaction; no file, no row. The grader's sizing lookup
(`measured_grader_peak`) reads only rows that ran at the declared limits, since a run
under lowered limits peaks below them, and only from jobs that succeeded, since a failed
job's grader may have stopped early; it stops lowering after any out-of-memory kill or
verifier timeout, or a lowered run whose OOM watch broke (`oom_watched`, `verifier_timeouts`).
It answers only for a known agent, so NULL-agent rows never size another job's grader.
Since 2026-12-03 (STA-170) each row also keeps `disk_peak_gib`, the boot disk's highest
use in GiB rounded up, read at every 5 s sample and once more when sampling stops (NULL from a VM that
predates it). The agent's disk lookup
(`measured_agent_disk`) takes the largest over every agent-phase row of the job's one task
in the same account, any agent or model, failed and censored runs included, since a peak
only ever raises the next agent's disk. Both lookups read only attempts metered to the
launching job's account (`compute_usage_attempts.user_id`, the job's `submitted_by`; NULL,
a launch the platform pays, matches only NULL). A pooled peak let one account's disk-filling
runs raise another account's metered disk by 20 GB per full-disk run up to the cap, so
since 2026-12-03 (STA-170) each account's first run of a task is sized from its declaration.

When a Batch phase supplies them, `record_close` stores `cas_read_bytes`,
`registry_pull_bytes`, `net_rx_bytes`, and `net_tx_bytes` on `compute_usage_measurements`
once per attempt (`ON CONFLICT DO NOTHING`) as untrusted observations through the
existing `_record_measurement` path (STA-987). `PhaseUsage` normalizes malformed,
negative, conflicting, or out-of-range transfer byte integers above signed 64-bit
`BIGINT` (`2**63 - 1`) to `None` before storage so an out-of-range transfer byte
observation cannot roll back a compute close; missing stays `NULL` distinct from
measured `0`, and a map-only `registry_pull_bytes_by_region` does not populate
`registry_pull_bytes`. No `transfer_usage_events`, transfer ledger watermarks, ledger
debits, or Stripe usage deliveries are emitted from VM-reported totals because the
shared Batch VM identity can overwrite `jobs/` objects and a privileged VM controls its
own usage file (ADR-0036, TM-27, [STA-987](https://linear.app/standard-environments/issue/STA-987)). Phase collection of these counters is
tracked separately in STA-988, and VM transfer billing waits on an authenticated source.

A lane that keeps a phase report but names no phase for an attempt means that attempt
never started. A lane with no report falls back to launch-to-terminal time, marked
`launch_to_terminal`. If the report cannot be read at the ack, the attempt is left
open. Some terminal paths skip the ack: a launch that runs out of attempts in
`store.nack`, `fail_pending`, `fail_unstarted_launch`. For those, `remote-lane-reconcile`'s
folded `usage_close` step (`close_usage_attempts`) runs `close_terminal_attempts` at the reconcile interval (300 s default), closing every
open attempt of a finished job at the job's `finished_at`. The step is disabled when
`GE_WORKER_USAGE_CLOSE_ENABLED` is false (the default, enabled on the main VM). When
enabled and idle it reads the partial pending-job index once and commits nothing.

The job's `usage_close_pending` flag is set when its status becomes terminal with
an open attempt, or when a late job-attempt insert commits while the job is terminal.
PostgreSQL takes the same job-row lock for late inserts and recovery. The attempt
trigger runs at commit, so a backfill that writes the attempt and its close in the
same transaction needs no job lock or mark. An attempt with no matching job keeps
its book row without a recovery mark. The reconcile takes marked jobs by ID in
order, skips locked jobs, and reads their open attempts by subject key. A failed
close keeps the flag. A complete pass clears it in the close savepoint, including
when a direct close already wrote the last row. The existing report fallback marks
`report_unavailable` if the final read still fails.

During rollout the migration marks existing open terminal jobs by key, and a
follow-up transactional revision (`20261213_usage_close_pending_stats.py`) runs
`ANALYZE job_submissions (usage_close_pending)` so PostgreSQL has column
statistics for the partial index. Older workers still write attempts, closes and
status with the same SQL, which fires the new triggers where applicable. Their direct closes can leave a mark for the next
reconcile to clear. The append-only books and the single-close ledger rule stay
in `record_close`.

## Who pays

`packages/ge-core/src/ge_core/metering/payer.py` maps an outcome to a payer:
completed, failed and cancelled are the user's, preempted and never-started the
platform's. A failure reason is read through `failure_kind` (ge-core `retry_policy`:
its `RETRY_POLICY_REGISTRY` row's kind, else the kind of that name): platform error
kinds and `PLATFORM_FAILURE_REASONS` (stale runner image, missing runner code, GPU
shape gap, the worker's own result processing, a runner image it could not prepare, a
finished run with no result) are the platform's; anything unknown is
the user's. `USER_PAID_REASONS` lists reasons the user pays for whatever their kind:
`artifact_collection_failed` (2026-12-02, STA-170) is a `platform_failure` kind, but an
agent that fills `/app` itself also ends that way, so the user keeps paying, as before
the reason existed. That override came with `PAYER_RULE_VERSION` 2026-12-02.1, and
`test_metering_registries.py` pins the version to a digest of the rows and both reason sets. An attempt with no user is the platform's. An operator rerun of a void
trial (`void_trial`) or of a trial a group cancel stopped (`cancelled_trial`, added
2026-11-03 with `PAYER_RULE_VERSION` 2026-11-03.1) is the user's own spend. Reservation
holds, Cloud Build and review runners are platform lines. A review runner is a Batch VM named
`review-runner-*` that serves GitHub review jobs. Since `COST_CLASS_VERSION` 2026-12-04.1 the
`review-runners` row claims a review runner's lines by resource name before `batch-vm` does,
and since `2026-12-12.1` (STA-842) a second `review-runners` row also claims Compute Engine
lines whose `batch_job_id` starts with `review-runner-` (such as External IP lines, which omit
`resource_name`), so allocation no longer splits their cost over users' attempts. Since
`2026-12-15.1` (STA-1000) a `zero-pilot` row, after `control-plane-vms`, claims Compute Engine
lines whose resource is `ge-dev-zero` (the Zero VM) or `ge-dev-zero-data` (its data disk), bare or
as a path, as always-on. A line an earlier row (reservation hold, review runner or job) matches
keeps that row's class. These lines were unattributed before. The owner's month view now counts
them under always-on Compute Engine. Allocation reads only `run_compute` lines and charges read
none, so both are unchanged. `is_transfer_bill_line` keeps its own control-plane regex, so Zero's
egress stays out of owner transfer billed cents. Lines imported before each rule keep their class,
so a key restated after a release can have lines in both classes. `failure_class` applies the same
reasons to evaluation
statistics: a system error kind or platform reason is `system`, anything else is `agent`. It is
only the first of the rules that decide who caused a failed trial for the Analyze board and its
CSV export (`board_inputs.class_of_failure`, listed in [Analyze board](analyze-board.md)).
`USER_PAID_REASONS` changes only the payer, so `artifact_collection_failed` stays `system`.

## The bill

The `ge-billing` Cloud Run job (`ge_worker.billing_job`, `billing_job.tf`) runs daily at
00:30 UTC from Cloud Scheduler with its own CPU and connections: it syncs public list prices
from the Cloud Billing Catalog API (`ge_core.adapters.price_catalog`, `ge_worker.price_catalog`,
Compute Engine `6F81-5844-456A`, Cloud Run `152E-C115-5142`, Cloud Storage `95FF-2EF5-5EA1`, Artifact Registry `149C-F9EC-3994`, and Networking `E505-1604-58F8`, using ADC with no API key and
expanding multi-region SKUs per region — normalizing global addresses and global transfer SKUs via `price_region_for` — and keeping SKUs the catalog's optional `accept_sku` predicate accepts, which defaults to `prices_sku`; stored rows pass both that predicate and the worker sync's own `prices_sku` filter), imports the bill, then
prices the books. A failed Catalog API read is logged and does not stop the bill import or
allocation. The worker's folded `usage_close` step still runs on the worker because
only the worker reads a lane's phase report (attempts closed there wait up to a day for the
next billing pass, while live closes write their estimate at close). Accounting left
the worker on 2026-10-30, after a pass starved the dispatcher and no job started for 22
minutes. Since 2026-11-14 a failed or timed-out execution emails the "GE billing pass
failed" alert in `alerting.tf`; the next pass starts from the import's watermark.
Catalog sync writes `source='catalog'` rows dated `min(effectiveTime's BILL_DAY date, pass's bill day)`
(falling back to the pass's bill day when `effectiveTime` is absent) and diffs only
against earlier `catalog` rows via `same_price()`, while `_refresh_prices` writes and diffs
only `source='bill_export'` rows, so the two streams never silently overwrite or ping-pong
each other.

The import writes each window with one bulk insert, and `write_billed` reads every
waiting line's attempts in one query, so neither costs a round trip per row.
`write_billed` and `write_estimates` find their waiting rows with `NOT EXISTS`, and
`write_billed` finds those lines' attempts with one `IN` over a union of joins, so
Postgres hash-joins all three reads. Written with `NOT IN`, the list of 212,000 matched
lines outgrew the 4 MB `work_mem` on 2026-11-14 and Postgres scanned it again for each
bill line, so two passes ran to the job's six-hour timeout with the database at 100% CPU.
Since then `billing_sessions` (`billing_job.py`) gives every connection the job opens a
5-minute `statement_timeout`, set when the connection opens, so no pass statement can hold
the database longer: Postgres cancels it, the pass raises, the execution fails, and the
next pass resumes from the import's watermark. The limit is the job's own: the API and the
worker open their connections without it.

The import reads the detailed export through BigQuery REST,
a day of export time per window, partition-filtered on export day (the partitions
follow export day: the 2026-10-01 partition holds usage back to 2026-09-01). Money is
summed as `NUMERIC`, since the `FLOAT64` cost column summed to 344.36599999999908
for September's $344.366. Each line is classified by `COST_CLASS_ROWS`
(`cost_classes.py`): run compute, platform, always-on or unattributed. A later line for
a held key is a restatement, booked into the next open month when its own is closed.
Each window also learns unit prices for the SKUs an estimate prices, adding a row
only when the price moves by more than the measured rounding jitter.

The pass then backfills estimates for any closed attempt that still has none (pre-rate attempts or
shapes priced late, `write_estimates`; append-only estimate rows written before the 60-second
Compute Engine minimum landed are kept as written), bills run-compute lines to
their exact `batch-job-id` attempt (or splits a label-only line by tracked seconds),
and splits each day's run-compute pool per service, part by part. `pricing.part_of` names
each bill line's part from its SKU: `gpu:<model>`, `cpu`, `memory`, `disk`, `address` (page label
"Public address") or `other`. `gcpbatch.external_ip` is one switch for every VM, so `part_uses`
gives each VM attempt one address and an address line splits by seconds alone, whatever the
machine size; a Cloud Run execution holds none. A part's dollars go to the attempts that used it,
weighted by GPU-seconds of that model or by vCPU-, GiB- or disk-GiB-seconds. A part no attempt
used, and `other`, are split by seconds weighted by machine size. Open months' splits are
rewritten on the next daily pass and closed months are not. Each allocated row records its part, and a billed row takes its
part from its bill line. The page lists each attempt's billed and allocated amounts by part
and each person's GPU dollars, so a GPU charge is shown as GPU (principal, Q12, 2026-10-18). Cloud Run executions are never billed per run; they carry an
estimate and an allocated share. Since the daily pool is split only across executions
that were recorded, an execution that skipped the meter would raise everyone's share
without showing up anywhere. To catch that, `cloud_run_days` lists each day's Cloud
Run jobs pool beside the summed estimates of the executions started that day. It moves
no money and sets no threshold.

Each pass ends by naming the bill lines that jumped in it (`ge_worker.cost_jumps`, since
2026-11-12). A line is one service and SKU. Its usage day is a jump when the day's net
cost is at or above `GE_WORKER_COST_JUMP_FLOOR_USD` (default 1) and at least
`GE_WORKER_COST_JUMP_MULTIPLE` (default 3) times the line's own average over the seven
days before, with a missing day counted as zero. Every usage day the pass imported a
line for is judged, so a pass catching up on several days of export judges each one.
A pass reports a jump only when it was not already true of the lines exported up to the
pass's starting watermark, so each jump is reported once and no record of past reports
is kept. The first import of a bill reports nothing. A pass whose pricing step fails
still reports, because its import has already moved the watermark and no later pass
would see those jumps as new. The pass logs one WARNING line,
`cost lines jumped n=<count>: <day> <service> / <sku> $<cost> (7-day avg $<average>); ...`,
which the "GE bill line jumped" alert in `alerting.tf` matches and emails. The rule names
no service or SKU, so a line new to the bill is covered the day it reaches the floor. It
does not see slow growth, a line that was already high, or a day under the floor.
Replayed read-only over production's imported bill, pass by pass from 2026-11-04 to 12,
it reports 12 jumps in 6 of 35 passes, none of them twice: Cloud NAT data processing of the 6th ($19.49 against
$5.91) in the pass at 00:30 UTC on the 7th, and registry inter-region egress of the 10th
($7.33 against nothing) in the pass at 12:30 UTC on the 11th. The rest were the Spot
lines appearing on the 10th and Cloud Run job spikes on the 6th. It moves no money.

Each usage day is reported once, so a line that ramps up over several days is reported for each
day that reaches the floor and three times the week before it. The Spot Preemptible N2 core and
RAM lines did so for the 12th, after `gcpbatch` defaulted to Spot (#1729): $3.74 and $2.33
against averages of $0.50 and $0.31, in the pass of 2026-11-13 00:30 UTC. Nothing was broken.

## The month close and the owner's page

`POST /admin/compute-usage/months/{month}/close` (owner only, `deps.FreshOwner`: requires fresh OIDC `auth_time` within `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS`, 900 s default, else 403 `reauthentication_required`) refuses a month that has
not ended on the bill day's calendar (the page offers no close until then; principal, Q13,
2026-10-18) and a closed month before reading anything, reads Google's invoice total live (a failed read answers 502),
then under the import lock, which every write of the pass also takes, reads that
total again if a sync booked into the month meanwhile and writes one close row with the user, platform,
always-on and unattributed lines, the restatements carried in from closed months, the
cent-rounding residual, and the differences. Settings → Compute usage shows the same
figures: months, lines with always-on by service, per-organization and per-user totals at the markup
(each sum beside how many attempts are running, unpriced, pending or unmatched), the
gap (margin at the markup on user-paid compute, less always-on, per cost basis), accuracy by lane
(a lane whose attempts are billed per run reads pending until its bill matches), Cloud
Run by day (`/months/{month}/cloud-run-days`), and a paged attempt drill-down where
a missing number names its state instead of $0.00. The month list, month books, and each person's features and attempts come from the stored
views below over Zero, and from these routes only when Zero is disabled or unavailable. A person reads as their saved name and role
(`PersonName`), "Unnamed" if they saved none, and a dash while the names load or after the lookup fails. One page clock arms one one-shot timer at the next bill-day or known markup boundary. A REST-backed read rereads when that timer reaches a boundary, when a crossing kept while Zero was pending or authoritative reaches REST, and on mount when its cached result predates the latest boundary; it never reads on a schedule. A Zero-backed render uses the advanced clock and newly answered markup rows. `compute-usage-clock.test.tsx` covers the pending handoff, the crossing and mount rereads, and the REST bill-day and known-markup boundaries. It also holds the page to one armed boundary timer, a per-key in-flight read, and one queued reread per in-flight request. An empty `?month=`, `?organization=`, `?user=` or `?feature=` query parameter in the URL reads as absent (`useDrill`), so `?month=` selects the first listed month's books (or the empty month list) and marks its `page_load`. A `?month=` the list does not hold stays selected while the list loads and then falls back to the first listed month's books, leaving the URL unchanged.

Since 2026-12-07 (STA-65) the page lists the month by organization above People. An attempt counts
under the organization stored on it, or under `platform` when it has none. Picking one sets
`?organization=`, and People, features and attempts then show only that organization's attempts;
Lines, accuracy, Cloud Run by day and the close always cover all of them.
`GET /months/{month}/organizations` lists them, and the users, features and attempts routes take an
optional `organization_id`. All four are owner only, like the rest: an organization's own owners
and members cannot read them, and read [what they are charged](#what-accounts-are-charged-sta-65)
instead.

The read routes take their numbers from two stored tables (migration `c7d2e5a19f43`,
2026-11-14), not from the books. On 2026-11-14 from 19:10 UTC the page's four month reads took
85 to 113 s, each summing every amount of November in the one API process, and held the shared
pool long enough to stall other pages. `compute_usage_attempt_numbers` holds each attempt's
estimate, billed and allocated cents and its parts; `compute_usage_month_lines` holds each
month's lines and its Cloud Run pools by day in a JSON document, and its newest usage day only in
the `latest_usage_date` column, which the month list and the month route both read. Statement triggers on the
books append asks in the writer's commit. A new attempt asks for its numbers, and for its
month while the month has no row. A new amount asks for its attempt's numbers. A new allocated
amount also asks for its booked month and for its (service, day) in `compute_usage_day_asks`,
since the new run replaces that day's earlier shares; the worker rewrites every attempt any run
of the day gave a share to. The trigger asks per statement and joins nothing, because
`allocate_day` inserts one row per statement (a 2,285-row run is 2,285 statements). The triggers
run inside the billing job's statements and so under its 5-minute `statement_timeout`. On a
production-size copy on 2026-11-15, with them in place, that run's slowest statement took 0.032 s,
and one day's 11,458 bill lines took 0.45 s in one insert. A new bill line asks
for its booked month and its usage month. Each ask wakes `queue:compute-usage`, and
the worker's control consumer (`services/compute_usage_stored.py`) rewrites the asked rows with
`attempt_numbers` and `month_lines`, the same calculators a read used before, then deletes the
asks it answered. On Cloud SQL the control worker with `usage_close_enabled` owns that consumer.
Local workers on shared Cloud SQL leave the asks for it, and isolated Postgres workers still
rebuild their own views. The consumer drains what waits at start, retries a failed pass on a backoff
that doubles with no ceiling, and no reconcile row wakes it (the `compute-usage-asks` row went
with PR 35a, 2026-11-17): the next ask's insert ends a long wait. A pass that finds another
worker holding its rewrite lock counts as failed too, so a holder that exits before its commit
leaves asks the skipping worker retries itself. At worker start it asks for
every row missing or of an older
`NUMBERS_VERSION` or `LINES_VERSION`; the months it asks for are the booked and usage months of
every bill line, the booked month of every allocated amount and the start month of every
attempt, the months the triggers ask for. A read calculates live any attempt or month whose row is
missing or of another version, so a figure is never absent, only as late as the pass. The month
list shows a month when a bill line is booked into it, an attempt started in it, a Cloud Run jobs
run-compute line is dated in it, or an allocated amount is booked into it: the rows its page sums
(`month_lines`, `cloud_run_pools`, `_allocation_filters` and the attempts). A month holding only a
Cloud Run pool dated in it, or only allocations booked into it, lists with no newest usage day
while its row is stored, stale or only asked. A month whose only lines dated in it are of another
service stays unlisted, since its page shows nothing. A month with booked lines and only an
outstanding ask is listed too, including one whose current row was stored with no newest usage day
(only allocations or a pool then): its asked month is read from the books until the pass stores it.

The list takes a month's newest usage day from its current row, or from the books when the month
has only a stale row or an ask. A current row with no newest usage day held no booked line when
stored, so for it and for every live month the list reads only the pool and allocation rows, by
the predicates `cloud_run_pools` and `_latest_runs` also use. It reads all three in one statement,
so a pass that stores a month between two reads cannot hide it. The
attempts drill-down shows a close only when the attempt's view already had it, so a close
committed between its two reads cannot sit beside a running outcome. A month's
lines rank only the allocation runs booked into that month. So when a later run for the same day
books into a later month, the earlier month's lines do not change, and its booked month is the
only month the run asks for. The month close still reads the books live under the import lock.

The same consumer also prepares `compute_usage_month_views`, one owner-keyed document per
month with its lines, raw totals, user-paid totals, users, per-user ranked `user_features`
(since version 2), `organizations` (since version 3), each sum's `charged_cents` (since version 4), an owner-only `transfer` reconciliation summary comparing estimated transfer cost, user-charged transfer cents, and billed egress/NAT lines outside `RUN_COMPUTE` (introduced at `VIEWS_VERSION = 5`, STA-957, and recomputed at `VIEWS_VERSION = 6`, STA-993, so stored owner views include Cloud NAT processing; the shared attempt projection version follows the same constant, [ADR-0048](../adrs/adr-0048-per-user-transfer-metering.md)), accuracy, days and close, plus `compute_usage_attempt_views`
(migration `e8c4b1f92a61`, 2026-12-03, STA-225), one owner-keyed row per attempt (`attempt_id`
PK) carrying `organization_id` (migration `c41f7d90b2e6`: the attempt's, or `platform`; null on a
row not yet rewritten) and its REST sort columns (`month`, `user_id`, `feature`, `started_at_key`,
`attempt_key`, `has_estimate`, `estimate_cents`, `has_billed`, `billed_cents`, `outcome`) and
raw JSON `document` before markup. Since migration `c874a1f9e302` (2026-12-13, STA-874), three
concurrent composite sort indexes (`ix_compute_usage_attempt_views_month_user_{billed,estimate,outcome}`)
cover `(month, user_id, <sort keys DESC>, started_at_key DESC, attempt_key, attempt_id, organization_id, feature, owner_key)`
so Zero avoids full SQLite temp B-tree sorts on large user-months and filters trailing scope/owner columns inside
the index without heap lookups (retaining `month_user` and `month_user_feature` for `started`; rare feature slices
sorted by `billed`/`estimate`/`outcome` scan the user-month index entries rather than `month_user_feature`).
Because production Zero runs without PostgreSQL DDL event triggers, the migration calls `zero_publication.notify`
once after all three concurrent builds succeed, advancing the publication generation and triggering a full Zero
replica resync (nothing serves `:4848` during the resync and first backup; 3 to 8 minutes for the copy alone in
2026-12-04–12-06 Cloud SQL logs per `infra/zero/README.md`, while clients fall back to REST). In the same transaction as `compute_usage_month_views`,
`_sync_attempt_views` compares each attempt's mutable fingerprint (`attempt_fingerprint`)
against stored rows, fetches and upserts only changed or new attempts in wire-limit batches
(`32,767 // 15` rows) with `ON CONFLICT (attempt_id) DO UPDATE ... WHERE ... IS DISTINCT FROM ...` so unchanged
attempts emit no WAL, then removes any deleted attempts for that month. The month document's always-on services are stored as an ordered list of pairs, since JSONB reorders object keys.
Each entry of `organizations` holds its totals, its own `users` and `user_features`, and the name, kind and creator
the `organizations` table had when the month was last rewritten. The names are copied because Zero sends a
viewer only the organizations they belong to.
A separate
owner-keyed row holds each markup and its effective date. Numbers are stored before markup is
applied, so a read prices every month, closed ones included, at the markup in effect on the Pacific bill day
of the read. The Settings page reads them over
Zero (`zero-display-sync.md`, Compute usage) and applies the markup in the browser with the same
half-up rounding. A first global ask backfills the views;
`compute_usage_view_state` holds the ordered month index and becomes ready when that pass
commits. Any pass, targeted or global, publishes the index and readiness only when every
listed month has a stored document and none has pending lines. That document can be the
previous one for one pass: a month-line commit can append its view asks after this pass
has read, the next wake rewrites them, and a lost views lock retries on failure backoff.
Otherwise the pass keeps the last stored index. The view asks that a month's lines commit
append trigger the pass that publishes them. The pass reads the pending month asks after
the index, so a ledger write that commits between the two reads is held, never listed. The consumer alone writes
the index, so opening it need not sync every month's full document. Number rewrites ask for
their attempts' months; month-line rewrites ask for their month and for all months because a
later export day can change older pending counts. The month and view asks carry the owner key,
so the replica can tell an unbuilt month without exposing the queue to other users.
An attempt close and a month close append their own asks in the
writing transaction. Each ask sends the existing `queue:compute-usage` wake. The consumer
holds a view-rewrite lock, stores the new documents and removes only the asks it read in the
same transaction; an ask committed during the pass stays for the next pass. Writers append asks
instead of updating a shared month row. The last stored document remains available while work
waits: its lag is the consumer's normal processing time, plus any outage and startup recovery.
There is no fixed upper bound when the worker is unavailable or repeatedly fails.
The Zero reader keeps already stored months visible through that lag.

`uv run python -m ge_worker.usage_backfill` rebuilds history from 2026-08-01 with the
live keys, so it is safe to rerun; its records say what history could not.

Task QA backfill requires a broker heartbeat for the latest generation. A new
generation clears the prior heartbeat; an execution name, terminal timestamp or
usage record written before `:run` alone cannot prove runtime. Without a heartbeat,
backfill leaves the attempt for the provider close and may leave it open if that
close is unavailable. When that generation already has
an attempt, its recorded launch time supplies the close's start, marked `launch_to_terminal`.
A missing legacy attempt retains the session-creation start and current-template flags.
The eligible-session query joins the current generation's recorded start by attempt key.
The terminal timestamp supplies the end when present, with heartbeat as the legacy fallback.
Existing closes are preserved, including a provider report that the execution never started.

## What accounts are charged (STA-65)

Since 2026-12-08 an account can read what it is charged, and an owner of a shared organization
what that organization is charged. Neither is sent our cost or the markup
([ADR-0020](../adrs/adr-0020-accounts-see-charges-not-cost.md)). No payment is taken. Settings → Charges shows the account
and shared organization charges by month.

`charge_cents` (`ge_core/metering/charges.py`) is the one rule for an attempt: the charge rate
fixed at its launch, times the seconds it ran, in whole cents. It gives no charge to an attempt
that:

- is still running;
- the platform pays for;
- launched with no charge rate;
- launched before 2026-12-08 on the bill day's calendar (`CHARGES_FROM`).

Since STA-831 ([ADR-0039](../adrs/adr-0039-compute-charges-post-to-ledger.md)) `record_close`
also posts that charge to `ledger_entries` as one `compute_charge` entry, debiting
`organization:<id>` and crediting `platform:compute`, with the attempt as `ref_id` and
`transaction_id`. It writes it in the close's transaction, only when that call inserted the close,
so every close path (live meter, terminal ack, reconcile sweep, Cloud Run jobs, usage backfill)
posts it once. It posts only for an organization whose `organizations.charges_from` is set and at
or before the attempt's launch, and never 0 cents. Every organization's `charges_from` is NULL
until one is enrolled, and a trigger refuses one before the clock at that write (`clock_timestamp()`), so no charge shown before
enrollment becomes an entry. Since STA-920 ([ADR-0043](../adrs/adr-0043-organization-balance-and-grants.md))
each entry moves its organization's `organization_billing.balance_cents` at commit.
[Stripe Checkout](organizations.md#stripe-checkout-sta-937) funds that same balance, and
successful refunds and dispute withdrawals lower it. A failed or canceled refund restores its posted debit.
Since STA-950 ([ADR-0046](../adrs/adr-0046-prepaid-launch-gate.md)) the launch gate reads it,
subtracts that organization's running work (`in_flight_charges` with `launched_from` set to
`charges_from`), and refuses new work for an enrolled prepaid organization left at 0 cents or
less ([organizations](organizations.md#prepaid-launch-gate-sta-950)).

With [Stripe usage enrollment](../adrs/adr-0047-stripe-usage-meter-delivery.md),
the close also writes a meter delivery in the ledger transaction (and since STA-983,
whole-cent `transfer_charge` ledger debits write `stripe_usage_deliveries` rows with
`attempt_id = NULL`, `transfer_event_id = event_id`, and `identifier = ge:transfer:{event_id}`
when `stripe_usage_from` covers `occurred_at`; any pre-boundary sub-cent watermark remainder
rides into the first post-`stripe_usage_from` whole-cent debit). The launch
must meet both `charges_from` and `stripe_usage_from`, including on a recovery
close or backfill. `stripe_usage_from` defaults to NULL, accepts a future time
for billable organizations, and excludes attempts launched before that time.
The control worker sends the ledger's whole cents to the configured Stripe
meter. It records delivery and failures in the private outbox. Settings →
Charges continues to read the local usage books and wallet.

The view rebuild writes two tables in its own transaction (migration `8f3a6d1c50e7`). It leaves an
unchanged row alone, and raising `VIEWS_VERSION` to 4 filled them (`VIEWS_VERSION = 5` in STA-957 adds transfer charges and the owner-only `transfer` reconciliation summary; `VIEWS_VERSION = 6` in STA-993 recomputes stored owner month views after Cloud NAT processing classification, and the shared attempt projection version moves with it). Both leave out launches before
`CHARGES_FROM` and attempts with no user. `sync_charges` also unions user-paid non-ingress `transfer_usage_events` grouped per `(month, organization_id, user_id, feature)` into `compute_charge_totals` and one `subject_kind='transfer_month'`, `subject_id=month` row in `compute_charges` (rounded half-up from exact summed `charge_micros`, exposing zero cost/markup/rate columns), and `months()` / `ask_for_stale_rows()` union `transfer_usage_events` bill months. `computeFeatureLabel` maps `task_pull`, `harness_pull`, `mcp_pull`, `artifact_download`, and `vm_transfer` to their display names.

| Table | One row per | Holds |
| --- | --- | --- |
| `compute_charge_totals` | month, organization, user and feature | the charge in cents, how many runs, how many still running |
| `compute_charges` | those and the run | when it launched, its charge in cents, and `running`, `charged` or `not_charged` |

A run's attempts are added together, so a retry is not a separate charge. A run still going shows
the charge of its finished attempts. An attempt with no organization is under `platform`.

| Read | Zero | REST |
| --- | --- | --- |
| an account's totals | `charges.mine` | `GET /charges` |
| an organization's totals by person | `charges.organization` | `GET /organizations/{organization_id}/charges` |
| a month's runs, of either | `charges.runs` | `GET /charges/runs` |
| live in-flight cents for active runs | — (server-only, ADR-0020) | `GET /charges/in-flight` |

Since STA-931 ([ADR-0044](../adrs/adr-0044-live-in-flight-charges.md)), migration `f3a8c6d21e94` also maintains a server-only `compute_usage_active` table (never replicated to Zero) holding currently open attempts, updated by `AFTER INSERT` triggers on `compute_usage_attempts`, `compute_usage_starts` (filling `running_at` while open), and `compute_usage_closes` (deleting closed attempts). `running_charge_cents` (`ge_core/metering/charges.py`) evaluates each active attempt's fixed `charge_micros_per_second` against elapsed running time using `estimate_from_rate` (returning `0` while queued with `running_at IS NULL`, unpriced, or before `CHARGES_FROM`, and applying Compute Engine's 60-second minimum once running). The prepaid launch gate calls `in_flight_charges` with `launched_from`, which reads only attempts with `started_at` at or after it. `GET /charges/in-flight` (optional `organization_id` owner-checked via `_check_owner`, optional Pacific `BILL_DAY` `month`) returns integer cents only (`as_of`, `total_in_flight_cents`, `by_feature_cents`, `by_person_cents` for org owners, and `by_run`), and the three REST charge routes include `in_flight_cents: int = 0` whenever charge rows are present. On Settings → Charges, `useInFlightCharges` skips fetching when `running === 0` and refreshes only on mount, scope/month switch, Zero `running`/`runs`/`chargeCents` transitions, or the manual **Refresh** button (zero timers or polling), showing live `In flight` amounts in Monthly total, Kinds of work, People, and Running rows of Runs.

The organization reads are for its current owners. REST answers 404 to someone not in it, and 403
to a plain member and for a personal or the internal organization. Zero sends those viewers no
rows, and takes an owner's rows away when they are removed.

Settings → Charges defaults to the viewer’s own charges and newest month with runs, and displays a Balance card (`balance-card.tsx`, `STA-951`) at the top for the viewer's owned `personal` organization under My charges or the selected owned `shared` organization under Scope (live via Zero `charges.balance` with REST fallback and Stripe Checkout top-up + one-shot return confirm, which refreshes the REST balance on a completed result even if the page has unmounted and shows its notice only while mounted). Current owners of shared organizations can select their organization; that scope shows totals by person as well as kind of work. Each month lists the total, run and running counts, then runs newest first, optionally filtered by person or feature, 50 per page: `PAGE_SIZE` in `routers/charges.py` and the browser's `CHARGE_PAGE_SIZE` are held equal by `test_the_browser_uses_the_api_charge_runs_page_size`, so Zero and REST pages list the same runs. The page sums cents from the charge-only reads. A running run can have a nonzero charge, and a charged run can be zero. Both Settings billing pages use `computeFeatureLabel` for feature labels, retaining unrecognized ids and using raw ids for filters. All lanes represented in the charge tables use the same display; launches before the cutoff are absent. Zero answers first, with REST fallback when it cannot. Losing ownership removes the scope once the organizations list settles without it; while that read is pending or failed the page shows the viewer's own charges and keeps the choice for when the list returns.

The enabled worker sums those same charge totals by organization during the view
rebuild. When the total exceeds `GE_WORKER_SPEND_ALERT_USD` (default $100), it
inserts into `compute_spend_alerts` in the view transaction, once per month,
organization and threshold. The internal organization and the `platform` group
are excluded. Each new committed row yields one warning for the platform owner's
Cloud Monitoring email. See [ADR-0042](../adrs/adr-0042-monthly-organization-spend-alerts.md).

The platform owner's reads carry the same amounts: `charge_cents` on each attempt and
`charged_cents` in each sum. They can differ from the amounts at the markup, which apply today's
markup to every month. Settings → Compute usage shows the actual charge in Total charged and the Charged column of organization, person, feature and attempt tables. The prior allocated cost figure is labeled Cost allocated to people. Pre-v4 documents lack charge fields and display a dash, as do attempts with no charge.

## Spend by user and organization in Google billing (#1796, STA-65)

Every Batch VM started for a user carries `ge-user` (`User.user_id`) and, since
STA-65 PR C, `ge-organization` (`Organization.organization_id`), so Google's own
billing tools can show spend by user or billing organization without these books.
`BatchJobRequest.user_id` and `BatchJobRequest.organization_id` are the one place
they are set. `GoogleBatchClient` writes them as `USER_LABEL` and `ORGANIZATION_LABEL`
on the job and its allocation policy, and Batch copies allocation labels onto each VM
and disk. Trial phases take the job's `submitted_by` and `organization_id` (kept on
the handle, `two-vm-gcp-batch.md`), and `gcpbatch`-lane plugin runs take their
launcher and `analysis.organization_id`, whom their usage attempt also names (the
credential owner pays only the model gateway's tokens). The values are UUIDs,
never emails: label values cannot hold `@` or `.`, and the export would carry personal data.
An id outside `[a-z0-9_-]{1,63}` (only a CLI-made id can be) is left off with a warning. That
is the ASCII part of Google's label rule, which also allows international lowercase letters;
they are not attempted, because Batch refuses the whole job over a label it rejects. The labels name who the
VM ran for and do not apply "Who pays": a preempted attempt these books give the platform
still carries its user and organization. The rollout cutoff differs by lane. A trial carries them only when it was
submitted after this shipped, because an earlier trial handle lacks those fields and its
later phases start unlabelled.

No test reaches Google, so the first labelled job after deploy is the proof:
`gcloud batch jobs describe` shows `ge-user` and `ge-organization` on the job, `gcloud compute instances describe` and
`gcloud compute disks describe` show them on its VM and boot disk while they run, and the export's
rows for that VM carry them within about a day.

To read it, open Cloud Billing → Reports, filter Labels to `ge-user` or `ge-organization` and group by that
label. For a month's totals per user, query the resource-level export the `ge-billing` job
imports (`GE_WORKER_BILLING_EXPORT_TABLE`), then match each id to its email in the `users`
table (or swap `l.key = 'ge-organization'` to group by billing organization). The query nets credits and prunes partitions as the import's `INVOICE_QUERY` does
(`billing_export.py`), so its totals match Reports' net cost:

```sql
SELECT
  l.value AS user_id,
  SUM(CAST(cost AS NUMERIC))
    + SUM(IFNULL((SELECT SUM(CAST(c.amount AS NUMERIC)) FROM UNNEST(credits) c), 0))
    AS net_cost
FROM `<billing export table>`, UNNEST(labels) AS l
WHERE _PARTITIONTIME >= TIMESTAMP_SUB(TIMESTAMP(PARSE_DATE('%Y%m', '202611')), INTERVAL 1 DAY)
  AND invoice.month = '202611'
  AND l.key = 'ge-user'
GROUP BY user_id
ORDER BY net_cost DESC
```

Three kinds of compute carry neither `ge-user` nor `ge-organization`:

- Cloud Run executions: plugin runs on the default lane and every Task QA generation. A `:run`
  can override env, task count and timeout but not labels, so every execution of the one
  shared job carries only the job's labels in the export. Their usage attempts in these books
  still name the user.
- Reservation holds: Compute's `Reservation` has no labels field. A hold is named
  `<batch job id>-res`, and its unused time is the `reservation-hold` platform line.
- Review runners (`ge-purpose=review-runner`): they serve GitHub review jobs, not a user's run.

## Access

Terraform gives the main VM's runtime account `READER` on the `billing_export`
dataset and project `roles/bigquery.jobUser` (`infra/control-plane/dev/billing_export.tf`,
`main_vm.tf`). Basic Viewer and Editor still cannot read it.
