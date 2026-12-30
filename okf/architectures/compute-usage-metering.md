---
type: architecture
title: "Compute usage metering"
description: "Append-only books that record who a metered attempt ran for, on what machine, for how long, how it ended and who pays."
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
  - "packages/ge-core/src/ge_core/metering/payer.py"
  - "packages/ge-core/src/ge_core/metering/pricing.py"
  - "packages/ge-core/src/ge_core/metering/shapes.py"
  - "packages/ge-core/src/ge_core/metering/transfer.py"
  - "packages/ge-core/src/ge_core/metering/usage.py"
  - "packages/ge-core/src/ge_core/adapters/google_rest.py"
  - "services/api/src/ge_api/services/launch_records.py"
  - "services/worker/src/ge_worker/refinement_ends.py"
  - "packages/ge-core/src/ge_core/adapters/cloud_run_jobs.py"
  - "packages/ge-core/tests/fixtures/cloud_run_jobs/get-plugin-run-final.json"
  - "packages/ge-core/tests/fixtures/cloud_run_jobs/job-get.json"
  - "packages/ge-core/tests/test_cloud_run_jobs.py"
  - "packages/ge-core/tests/test_gcp_batch_metering.py"
  - "packages/ge-core/tests/test_metering_registries.py"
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
  - "services/api/src/ge_api/db/unmapped_tables.py"
  - "services/api/src/ge_api/services/compute_accounting.py"
  - "services/api/src/ge_api/services/transfer_accounting.py"
  - "services/api/src/ge_api/services/transfer_metering.py"
  - "services/api/tests/test_compute_usage_active_migration.py"
  - "services/api/tests/test_transfer_accounting.py"
  - "services/api/tests/test_transfer_metering.py"
  - "services/api/tests/test_transfer_metering_migration.py"
  - "services/api/tests/test_stripe_transfer_delivery_migration.py"
  - "services/worker/src/ge_worker/billing_job.py"
  - "services/worker/src/ge_worker/lost_launches.py"
  - "services/worker/src/ge_worker/metering.py"
  - "services/worker/tests/test_billing_job.py"
  - "services/worker/tests/test_compute_metering_batch.py"
  - "services/worker/tests/test_metering_shadow_charges.py"
  - "infra/control-plane/dev/billing_export.tf"
  - "infra/control-plane/dev/billing_job.tf"
  - "infra/control-plane/dev/main.tf"
  - "infra/control-plane/dev/tests/billing_export.tftest.hcl"
  - "infra/control-plane/dev/tests/billing_job.tftest.hcl"
  - "infra/control-plane/dev/tests/main_vm.tftest.hcl"
---

# Compute usage metering

Users bring their own model keys, so the platform's own cost is compute. These books
record who a metered attempt ran for, on what machine, for how long, how
it ended and who pays. The [Search v2 builder](gcp-control-plane.md#search-v2-build-job)
runs as deployment maintenance. Its `run_template` call sends `{}` without
recording a usage attempt or passing an attempt key.

This repository records use and prices nothing. Prices, the bill import, the month close and
what accounts are charged belong to the build that takes payments (STA-1062), which plugs in
through the interfaces named below
([ADR-0062](../adrs/adr-0062-public-core-private-hosted-boundary.md)).

## The books

The migrations here create ten append-only tables, each refusing `UPDATE` and `DELETE`
through `compute_usage_append_only()`, with soft references only, so a deleted job,
analysis or user keeps its usage (R20).
`services/api/src/ge_api/db/tables/compute_usage.py` maps six of them: attempts, starts,
closes, measurements, month closes and transfer events. A build that prices usage maps the rest.
Autogenerate leaves a table with no class here alone
(`services/api/src/ge_api/db/unmapped_tables.py`). The ten are:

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
- `compute_usage_starts` (since 2026-12-13, STA-931, [ADR-0044](../adrs/adr-0044-live-in-flight-charges.md)), written once (`ON CONFLICT DO NOTHING`) when an open attempt enters its billable running state (`running_at`). Batch trial phases emit starts from `GcpBatchRunner._write_handle` (`_phase_starts` -> `LaunchMeter.started` -> `JobUsageMeter.started` / `record_start`). Metered Cloud Run jobs and Batch plugin runs (`BatchPluginJobs`) call `record_cloud_run_start` from their `poll` activities (`plugin_runs.poll`, `task_qa.poll`, `trace_conversions.poll`) once `ExecutionState.RUNNING` carries `view.start_time`. To heal Cloud Run cold starts (initial `poll` before `start_time`), transient DB errors, and pre-migration running jobs without new timers or provider API calls, both `mark_cloud_run_looks` and `mark_batch_looks` in `reconcile_remote_lanes` pass still-running views to batched fail-open `record_missing_starts()` (joining `compute_usage_active WHERE running_at IS NULL`).
- `compute_usage_closes`, written once when the attempt stops, carrying the outcome,
  the payer and the payer rule's version. Its time runs from `running_at` to `ended_at`; see
  [When a Batch machine's time starts](#when-a-batch-machines-time-starts).
- `compute_usage_measurements` (since 2026-11-01), written with the close of an attempt
  its lane measured: the largest trial's peak memory and cores, the VM's peak memory,
  out-of-memory kills and whether they were watched, verifier timeouts, the disk's highest
  use and any lowered container limits, keyed by the job's one task digest, agent and
  model (`graded_identity`); a regrade, which carries no agent, takes its source agent
  job's (`source_agent_job_id`), and a job of several agents or none is NULL.
- `compute_usage_amounts`, `compute_bill_lines`, `compute_prices`, `compute_markups` and
  `compute_month_closes`, which only a build that prices usage writes. The worker here reads
  `compute_month_closes` and hands the closed months to that build's policy (`load_closed_months`).
- `transfer_usage_events` (since 2026-12-14, STA-957, [ADR-0048](../adrs/adr-0048-per-user-transfer-metering.md)), one row per transfer (`task_pull`, `harness_pull`, `mcp_pull`, `artifact_download`, `vm_transfer`, `task_push`, `trace_push`) with its account, organization and exact `bytes`, plus an optional unique `event_key` for idempotency. Its four cost and charge columns are the registered writer's to fill. An `AFTER INSERT` statement trigger appends affected Pacific `YYYY-MM` months into `compute_usage_view_asks`. `MeteredStreamingResponse` and `MeteredResponse` wrap ASGI `send` to count exact transmitted body bytes on non-`HEAD` 2xx responses and record once in a shielded `finally:` session.

Pass `transfer_accounting=` to `ge_api.main.create_app`, `ge_api.cli.main` and
`ge_worker.main.main` to register a `TransferAccounting` writer (STA-1050).
`record_transfer_event` rejects negative counts, uses the supplied occurrence
time or the current UTC time and passes it with the session, `TransferMeta`
and byte count to the writer. The writer returns `RecordedTransfer` and owns
the event and its settlement. A writer error does not trigger a
second recording attempt. Downloads log recording failures and uploads catch
SQLAlchemy errors inside the upload transaction.
Without a writer the recorder inserts the event with its bytes and attribution and leaves
the cost and charge columns NULL for every kind, ingress included.

Accepted task, harness, skill overlay and trace uploads are recorded there too (STA-958), and so
is each live workflow session when it first ends (STA-1139), under the same `TRACE_PUSH` member as
a trace upload. `LocalTransfer` assigns the stored feature and subject pair before the recorder
writes each event.

For each saved workflow manifest or ATIF request (STA-1279), `paid_download` checks the
reader's credit through the registered `launch_admission` policy before storage opens. A refusal returns 402. The response meters
bytes sent to the reader under `artifact_download` for the organization returned by that
check. The `upload_session` subject holds the workflow run ID.

`ge_core/metering/pricing.py` holds `AttemptShape`, what a build's policy is given to price an
attempt: its lane, machine type, region, provisioning model, cores, memory, boot disk, GPUs and
whether the VM has a public address ([ADR-0019](../adrs/adr-0019-public-address-in-the-run-charge.md)).
This repository has no prices, SKU names, markups or cost classes.

## Recording launches

VM runners implement the record-only `RunnerLaunchMetering` port
(`packages/ge-core/src/ge_core/ports/runner.py`). The worker binds one meter in place
(`use_launch_meter`), never by copying the runner. `LaneSpec.meters_compute` makes every shared VM lane implement
it, so the next lane is a registry row, not a forgotten hook. The Batch runner closes a
succeeded phase or a replaced placement attempt itself; every other open attempt is
closed at the worker's terminal ack from the runner's phase report, or as never
started. Metered Cloud Run executions record the job template's shape (read with
`jobs.get`) before `:run` and close from the execution's own start and completion.
When the recorder returns a key, `:run` carries it in `GE_USAGE_ATTEMPT` (`ATTEMPT_ENV`),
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
and boot disk, so the attempt's shape names its cores and RAM. The Task QA
close runs inside the finish guard, so a books error never skips the secret delete.
A failed record (a template read error, a database error) is logged and the launch
goes ahead, since the books never refuse a run; a failed Cloud Run close is logged the
same way and leaves the attempt open.

A refinement job (STA-1415, [ADR-0092](../adrs/adr-0092-refinement-job-admission.md)) runs on a
Batch VM that another service creates, so admission writes no attempt. The worker writes it with
the start, or with the close if it never saw the job run (`ge_worker.refinement_ends`,
`refinement_jobs.record_machine`), keyed by the Batch job's id, with feature
`workflow_refinement`, lane `gcpbatch` and the round as subject. The machine is the one Google
names (`BatchJobView.machine`), and the admitted one only where Google names none (STA-1485).
`RefinementEnds.settle_named` does this for the jobs Batch's messages name, and `settle_open`,
the reconcile's `refinement_close` step, for every admitted job whose
`refinement_jobs.booked_at` is empty; the commit that closes the line sets it. Both read the
job from Batch and take its times from its own events. When no event has the start, the attempt's
own is taken; when none has the end, the job's last update.
A machine Google lost (exit code 50001, 50002, 50003 or 50006), and a job Batch no longer has,
close as `preempted`; one that never ran as `never_started`.

A deployment may bind a `ComputeAccounting` policy through
`ge_api.main.create_app(compute_accounting=...)`,
`ge_worker.main.main/run/serve(compute_accounting=...)` and
`ge_api.cli.main(compute_accounting=...)` (`ge_api.services.compute_accounting`,
STA-1049). With one bound, `_launch_rates` asks it for the attempt's two rates at the pricing
instant (`rates_at` or `started_at`), `record_close` stores its payer decision and rule version
and calls its `record_close_accounting` once, for the call that inserted the close
([ADR-0039](../adrs/adr-0039-compute-charges-post-to-ledger.md)), and run-group retries read its
payer. The policy answers `(None, None)` for a shape it cannot price.
With none bound, the attempt is stored with no rates, and `record_close` stores the close, its
payer from the public rule and its measurement, and nothing else.

The two rates are fixed on the `compute_usage_attempts` row at launch
(`cost_micros_per_second` and `charge_micros_per_second`, exact `Numeric`), so a price that changes
mid-run never reprices a running attempt. A launch may name `rates_at` to read its rates at that
instant instead of `started_at`; its running window still starts at `started_at`.

A close carries what the attempt used when its lane measured it. The Batch runner reads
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
`registry_pull_bytes`. No `transfer_usage_events` are written from VM-reported totals because the
shared Batch VM identity can overwrite `jobs/` objects and a privileged VM controls its
own usage file (ADR-0036, TM-27, [STA-987](https://linear.app/standard-environments/issue/STA-987)). The Batch runner fills these counters
in each phase's `usage.json` (STA-988, `two-vm-gcp-batch.md`), and VM transfer billing
waits on an authenticated source.

A lane that keeps a phase report but names no phase for an attempt means that attempt
never started. A lane with no report falls back to launch-to-terminal time, marked
`launch_to_terminal`. If the report cannot be read at the ack, the attempt is left
open. Some terminal paths skip the ack: a launch that runs out of attempts in
`store.nack`, `fail_pending`, `fail_unstarted_launch`. For those, `remote-lane-reconcile`'s
folded `usage_close` step (`close_usage_attempts`) runs `close_terminal_attempts` at the reconcile interval (300 s default), closing every
open attempt of a finished job at the job's `finished_at`. The step is disabled when
`GE_WORKER_USAGE_CLOSE_ENABLED` is false (the default, enabled on the main VM). When
enabled and idle it reads the partial pending-job index once and commits nothing.
The reconcile pass's log line shows the attempts this step closed as `usage_closed`
([temporal orchestration](temporal-orchestration.md)).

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
reconcile to clear. Closing an attempt once stays `record_close`'s rule.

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
`review-runner-*` that serves GitHub review jobs. `failure_class` applies the same
reasons to evaluation
statistics: a system error kind or platform reason is `system`, anything else is `agent`. It is
only the first of the rules that decide who caused a failed trial for the Analyze board and its
CSV export (`board_inputs.class_of_failure`, listed in [Analyze board](analyze-board.md)).
`USER_PAID_REASONS` changes only the payer, so `artifact_collection_failed` stays `system`.

For Spot Batch trial and grader phases (`provisioning_model == "SPOT"`), exit code `50001`
(`PREEMPTION_EXIT_CODE`) is booked as `preempted` (`payer = platform`, `reason = "spot_preempted"`):

- Non-operator Spot jobs read `task_preemptions` once when entering a terminal state
  (`GcpBatchRunner._with_preemptions`, failing open with a warning on read errors; `STANDARD`
  phases skip the call). Prior preempted slices are persisted on `PhaseRecord.preempted_slices`
  and written at close as `<attempt_key>-p1`, `<attempt_key>-p2`, ... with the parent attempt's
  fixed launch rates and no copied measurement (`_record_preempted_slices`), while the original
  `attempt_key` keeps the final counting run starting at `final_running_at`. When the first
  preempted slice reached `RUNNING`, its start upgrades to `machine_started_at`; a slice
  preempted before `RUNNING` keeps `running_at = NULL`.
- Exhausted non-operator Spot retries set `PhaseRecord.preempted = True` without changing the
  non-retryable `batch_job_failed` runner failure; `team_operator` Spot jobs set
  `PhaseRecord.preempted = True` when `spot_preempted` returns `True` (and `_close_job_attempts`
  also treats a failed non-succeeded phase of a `spot_preempted` job as `preempted`).
- Because Google labels each VM's bill lines with the job's `batch_job_id`, the external
  billing build's exact `batch_job_id == attempt_key` match in `write_billed` assigns each
  such line to the original `attempt_key` (not split across `-p1`/`-p2`). Ledger charges and
  estimates still read each attempt's own `payer` and `[running_at, ended_at]` close window.
- Non-Spot host-loss codes (`50002`, `50003`, `50006`) remain handled only by `RefinementEnds`.

## The bill

The `ge-billing` Cloud Run job (`ge_worker.billing_job`, `billing_job.tf`) runs daily at
00:30 UTC from Cloud Scheduler with its own CPU and connections. Accounting left the worker on
2026-10-30, after a pass starved the dispatcher and no job started for 22 minutes.

This repository has the job's entrypoint and no billing pass. Run as built here it exits 1 with
`this build has no billing pass`, so the execution fails and the "GE billing pass failed" alert
in `alerting.tf` emails. A build that has a pass replaces the module's last two lines when its
image is built (`_HOSTED_LAUNCHERS` in `scripts/build_hosted_image.py`). The "GE bill line jumped"
alert matches the `cost lines jumped n=<count>` line such a pass logs.

The `usage_close` step stays on the worker, because only the worker reads a lane's phase report.

## The stored figures

The triggers the migrations here create on the books append a row to `compute_usage_view_asks`,
`compute_usage_day_asks` and their sibling tables for each change, and wake `queue:compute-usage`.
A build that shows usage registers the consumer that answers them
(`WorkerRegistration.compute_usage_stored`), which the control worker runs beside its own. This
repository registers none, so here the asks stay unread. It also has no compute usage route or
page, closes no month and publishes none of these tables to Zero.

## When a Batch machine's time starts

Since 2026-12-24 (STA-1559) the `running_at` of a Batch attempt is when Google began billing its
machine, so the boot is metered. Batch reports a job RUNNING only once the machine has booted,
about a minute after Google starts billing it, and before this change the time ran from RUNNING.

`GoogleBatchClient.machine_started` reads the job's task, whose status events name the first
machine it was given, then that machine's `insert` operation in Compute Engine. The operation's
end is the start of billing. Compute keeps the operation after the machine is deleted: on
2026-12-24 a lookup found it for a machine created a week earlier, and not for one created 25
days earlier. The worker's `geBatchReserver` role carries `compute.zoneOperations.list` for it.

| Attempt | Where the start is read | Live start | Close |
| -- | -- | -- | -- |
| Trial phase | `GcpBatchRunner._looked`, kept as `PhaseRecord.machine_started_at` | the machine's | the machine's |
| Batch plugin run | `BatchPluginJobs.get` | the machine's | the machine's |
| Refinement job | `RefinementEnds._read`, once the job has ended | RUNNING | the machine's |

- When Google does not give the start, or the read fails, the attempt keeps the RUNNING time.
  The run itself is never affected.
- The worker's recurring reconcile asks for no machine, so a live start it fills in
  (`record_missing_starts`) is the RUNNING time. The close still uses the machine's.
- A job whose machine booted and never reached RUNNING is closed as never started.
- The time between a job's end and Google deleting its machine is not metered.
- A cancelled Batch attempt ends at its `CANCELLATION_IN_PROGRESS` event once the job reaches
  `CANCELLED`.
- Cloud Run attempts keep the start Cloud Run reports.
- An attempt closed before this change keeps the time it was closed with.

## What accounts are charged (STA-65)

An account may be shown what it is charged, never our cost or the markup
([ADR-0020](../adrs/adr-0020-accounts-see-charges-not-cost.md)). This repository charges nobody: it
has no charges page, route, Zero query or writer. Its migrations create the tables a build that
charges fills, `compute_charge_totals`, `compute_charges` and `compute_spend_alerts`.

`compute_usage_active` holds the attempts now open and never goes to Zero
([ADR-0044](../adrs/adr-0044-live-in-flight-charges.md)). `AFTER INSERT` triggers on
`compute_usage_attempts`, `compute_usage_starts` and `compute_usage_closes` add an attempt, fill its
`running_at` and remove it.

The `org_spend_threshold` alert in `alerting.tf` emails the platform owner when such a build logs
that an organization passed its monthly threshold
([ADR-0042](../adrs/adr-0042-monthly-organization-spend-alerts.md)).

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
imports (`GE_WORKER_BILLING_EXPORT_TABLE`, which Terraform sets on the job and only a build with a billing pass reads), then match each id to its email in the `users`
table (or swap `l.key = 'ge-organization'` to group by billing organization). The query nets credits and prunes partitions as the import's `INVOICE_QUERY` does, so its totals match Reports' net cost:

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
