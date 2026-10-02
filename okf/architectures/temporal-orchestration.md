---
type: architecture
title: "Temporal and Worker Orchestration"
description: "Evaluation jobs, the job dispatcher, housekeeping Schedules and dataset workflows all run on one self-hosted Temporal server."
resource: "services/worker/src/ge_worker/workflows/job_workflow.py"
tags:
  - architecture
  - temporal
  - workflows
  - orchestration
  - distributed-systems
  - retry-policy
timestamp: "2026-10-02T03:30:00Z"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - ".notes/tickets/functional/cancelled/154-multi-task-run-groups.md"
verified:
  by: "runner-preparation-boundaries"
  at: "2026-10-02T03:30:00Z"
  details: "Earlier: gRPC log noise (2026-09-30): ge_orchestrator/__init__.py now defaults GRPC_VERBOSITY to ERROR before temporalio loads grpc; no workflow, queue or schedule this note describes changed; re-read against __init__.py. Earlier: Harness release sync (2026-09-30): housekeeping gained the hourly harness-release-sync row (schedules.py, settings.harness_release_sync_interval_seconds, 0 disables; JobService.sync_harness_releases); the Schedules paragraph names it; test_schedules red then green. Earlier: Secret GC schedule (2026-09-29): housekeeping gained the weekly secret-gc row (schedules.py, settings.secret_gc_interval_seconds, JobService.collect_orphaned_secrets); test_schedules red then green. Earlier: Main VM layer 2 review (2026-09-28): the dataset queue now also carries CatalogSyncWorkflow and ImageLivenessWorkflow; re-read against ge_orchestrator/main.py, dataset_workflow.py and image_workflow.py. Earlier: PR 522 principal ruling (2026-09-28): job queues, the dispatcher id and housekeeping Schedules are scoped per deployment (TemporalSettings.for_deployment, Settings.job_temporal, schedules.schedule_id) so stacks sharing a namespace stay distinct; re-read against config.py, main.py, schedules.py, temporal_control.py; test_schedules and test_deployment_scope red then green. Earlier: PR 522 review round 3 (2026-09-28): retag also refuses unsealed finished image builds; test_job_deployment red then green. Earlier: PR 522 review round 2 (2026-09-28): replacements inherit the source deployment (jobs.py retry_agent_job/retry_grading_job, run_group_retries builders); bind refuses another deployment's row; KmsSecretStore.close; each red then green. Earlier: PR 522 review (2026-09-28): retag-deployment refuses in-flight rows; a failed worker start releases the control lease and flocks; remote reconcile's known set stays global with a note at the code; test_job_deployment and test_control_lease red then green. Earlier: Main VM layer 1 (2026-09-28): control is held by a per-deployment Postgres advisory lease (control_lease.py) on top of the work-dir flock, and job rows carry a deployment that scopes the start pass, cancellation delivery, orphan reconcile, admission, host-lane count and the route/retry/image-build sweeps; re-read against control_lease.py, main.py, activities.py, service.py, store.py and migration 471a1b2c3d4e; test_control_lease.py and test_deployment_scope.py green on ge_test_mainvm. Earlier: Invite friends (2026-09-25): merged with main after PR 503; read against activities.start_workflows and JobService.allowed_lanes; test_the_start_pass_leaves_a_lane_the_deployment_does_not_allow_unowned red then green. Dataset pipelines: dataset_activities._context's owner-only refusal survives the merge unchanged. Earlier: mTLS (2026-09-27): API, worker and orchestrator connect through temporal_control.connect_temporal with the GE_TEMPORAL__TLS_* certificate (test_temporal_control red then green); live e2e on 2026-09-27 from this worktree over the tailnet (ge-temporal:7233) with per-process client certificates, a disposable copy of ge-dev-pg migrated to 0a0bcd627c72 and namespace ge-e2e (both deleted after): gcpbatch job SUCCEEDED with one agent and one grader Batch job; docker job SUCCEEDED on the host queue; a job cancelled before capacity and one cancelled with its agent VM RUNNING both ended CANCELLED (agent Batch job CANCELLED, no grader); SIGKILL of the worker while the agent was SCHEDULED, then restart, ended SUCCEEDED attempts=1 with one Batch pair; all eight housekeeping Schedules ran through the server's system worker. A second docker task failed on a missing local verifier base image (environment, not the change). Earlier: PR 503 Devin round (2026-09-27): an AWS launch waits up to 10 s for its group's journaled intent (service.py _await_admission_intent, test_an_aws_launch_waits_for_its_groups_acquisition_intent red then green); worker suite 880 passed. Earlier: Rewritten against the branch code: ge_worker/workflows/{job_workflow,dispatcher,housekeeping,payloads}.py, activities.py, phases.py, schedules.py, main.py, ge_core/lanes.py, ge_api/db/session.py wake hook, and infra/temporal. Worker suite 849 passed on a fresh ge_test_temporal; live proof against the hosted server on a disposable ge-dev-pg copy recorded in the PR. The dispatcher's start pass skips rows on a lane the deployment's allowlist leaves out (GE_RUNNER__ALLOWED_LANES), so the hosted VM never starts a docker job on its own host queue."
  method: "Sonnet follow-up (2026-10-02): trusted-main source authorization removes builder-checkout lockstep without permitting unmerged source; late joiners replace only execution-timed-out runs within their unchanged original hold budget. Focused activity and both-provider preparation regressions passed. Conflict reconciliation: retained both source-backed changes and their validation receipts. Attestation only (tls.sh key identifiers, 2026-10-02): the frontend still requires mTLS from the API, worker and orchestrator; tls.sh only adds key identifiers to the certificates it mints (temporal-server.md). Earlier: PR599 signer-role boundary: read dedicated runner queue/entrypoint, catalog signing-config refusal, retained publication storage queue and independent Docker selection; role/routing/key-preflight regressions fail before and pass after. Production host, daemon and IAM separation remain unprovisioned. Earlier: PR599 preparation boundary (2026-10-01): read build destination/workflow authorization and worker _prepare_runner_image resets; three worker regressions failed before the fix, active-run retries and original deadlines pass after. Signed live GCP execution remains tied to c63; this batch has focused test evidence. Earlier: gRPC log noise (2026-09-30): ge_orchestrator/__init__.py now defaults GRPC_VERBOSITY to ERROR before temporalio loads grpc; no workflow, queue or schedule this note describes changed; re-read against __init__.py. Earlier: Harness release sync (2026-09-30): housekeeping gained the hourly harness-release-sync row (schedules.py, settings.harness_release_sync_interval_seconds, 0 disables; JobService.sync_harness_releases); the Schedules paragraph names it; test_schedules red then green. Earlier: Secret GC schedule (2026-09-29): housekeeping gained the weekly secret-gc row (schedules.py, settings.secret_gc_interval_seconds, JobService.collect_orphaned_secrets); test_schedules red then green. Earlier: Main VM layer 2 review (2026-09-28): the dataset queue now also carries CatalogSyncWorkflow and ImageLivenessWorkflow; re-read against ge_orchestrator/main.py, dataset_workflow.py and image_workflow.py. Earlier: PR 522 principal ruling (2026-09-28): job queues, the dispatcher id and housekeeping Schedules are scoped per deployment (TemporalSettings.for_deployment, Settings.job_temporal, schedules.schedule_id) so stacks sharing a namespace stay distinct; re-read against config.py, main.py, schedules.py, temporal_control.py; test_schedules and test_deployment_scope red then green. Earlier: PR 522 review round 3 (2026-09-28): retag also refuses unsealed finished image builds; test_job_deployment red then green. Earlier: PR 522 review round 2 (2026-09-28): replacements inherit the source deployment (jobs.py retry_agent_job/retry_grading_job, run_group_retries builders); bind refuses another deployment's row; KmsSecretStore.close; each red then green. Earlier: PR 522 review (2026-09-28): retag-deployment refuses in-flight rows; a failed worker start releases the control lease and flocks; remote reconcile's known set stays global with a note at the code; test_job_deployment and test_control_lease red then green. Earlier: Main VM layer 1 (2026-09-28): control is held by a per-deployment Postgres advisory lease (control_lease.py) on top of the work-dir flock, and job rows carry a deployment that scopes the start pass, cancellation delivery, orphan reconcile, admission, host-lane count and the route/retry/image-build sweeps; re-read against control_lease.py, main.py, activities.py, service.py, store.py and migration 471a1b2c3d4e; test_control_lease.py and test_deployment_scope.py green on ge_test_mainvm. Earlier: Invite friends (2026-09-25): merged with main after PR 503; read against activities.start_workflows and JobService.allowed_lanes; test_the_start_pass_leaves_a_lane_the_deployment_does_not_allow_unowned red then green. Dataset pipelines: dataset_activities._context's owner-only refusal survives the merge unchanged. Earlier: mTLS (2026-09-27): API, worker and orchestrator connect through temporal_control.connect_temporal with the GE_TEMPORAL__TLS_* certificate (test_temporal_control red then green); live e2e on 2026-09-27 from this worktree over the tailnet (ge-temporal:7233) with per-process client certificates, a disposable copy of ge-dev-pg migrated to 0a0bcd627c72 and namespace ge-e2e (both deleted after): gcpbatch job SUCCEEDED with one agent and one grader Batch job; docker job SUCCEEDED on the host queue; a job cancelled before capacity and one cancelled with its agent VM RUNNING both ended CANCELLED (agent Batch job CANCELLED, no grader); SIGKILL of the worker while the agent was SCHEDULED, then restart, ended SUCCEEDED attempts=1 with one Batch pair; all eight housekeeping Schedules ran through the server's system worker. A second docker task failed on a missing local verifier base image (environment, not the change). Earlier: PR 503 Devin round (2026-09-27): an AWS launch waits up to 10 s for its group's journaled intent (service.py _await_admission_intent, test_an_aws_launch_waits_for_its_groups_acquisition_intent red then green); worker suite 880 passed. Earlier: Rewritten against the branch code: ge_worker/workflows/{job_workflow,dispatcher,housekeeping,payloads}.py, activities.py, phases.py, schedules.py, main.py, ge_core/lanes.py, ge_api/db/session.py wake hook, and infra/temporal. Worker suite 849 passed on a fresh ge_test_temporal; live proof against the hosted server on a disposable ge-dev-pg copy recorded in the PR."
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
  - "services/worker/src/ge_worker/workflows/*.py"
  - "services/worker/src/ge_worker/activities.py"
  - "services/worker/src/ge_worker/phases.py"
  - "services/worker/src/ge_worker/schedules.py"
  - "infra/temporal/**"
---

# Temporal and Worker Orchestration

## One server, three kinds of work (source checked 2026-09-25)

Every evaluation job (`harbor_run`, `validity_gate`, `trial_analyze`,
`image_build`) runs as one `JobWorkflow` with id `job-<job_id>`. A singleton
`JobDispatcherWorkflow` per deployment (id `job-dispatcher.<deployment>`) starts those workflows, delivers
cancellation, and admits capacity. Its start pass skips any row on a lane the deployment's allowlist
(`GE_RUNNER__ALLOWED_LANES`) leaves out, so the row stays unowned. Housekeeping runs as Temporal Schedules. The
orchestrator runs `DatasetPublishWorkflow`, `DatasetImagesWorkflow`,
`CatalogSyncWorkflow`, `ImageLivenessWorkflow` and `RunnerPublicationWorkflow`
on the dataset task queue, shared by every deployment on the namespace. A
dedicated trusted runner-build worker serves `RunnerImageWorkflow` on the separate
runner-image task queue. The catalog worker refuses private signing configuration.
`CatalogSyncWorkflow` and `ImageLivenessWorkflow` answer calls the API waits on
(catalog sync, the submit-time registry probe), so the API never reads beast's disk. The earlier `RunWorkflow` stub is deleted.

`RunnerImageWorkflow` deduplicates demand-driven preparation by provider,
repository and toolchain contract. It reuses a verified publication or builds
from a clean committed snapshot on the dedicated trusted runner-build host. The evaluation job retains its exact
run ID while waiting in PREPARE; a cancelled job never cancels the shared build. A late joiner may replace an execution-timed-out run within its own original 45-minute hold budget; activity and application failures remain terminal.
The activity has three attempts and a 45-minute overall ceiling. See
[runner image readiness](run-submission.md#runner-image-readiness-2026-10-01).

`RunnerPublicationWorkflow` retains the trusted build receipt for each provider,
repository and contract. Providers query that receipt before adopting a digest;
matching OCI labels alone cannot authorize replacement. The workflow stays
running so the receipt survives completed-history expiry. The preparation build
still has its finite deadline, and old unversioned results are not receipts.

The `job_submissions` row stays the read model and the only state machine:
`phases.phase_of(row, now)` names the next step (DONE, CANCEL, TERMINALIZE,
POLL, LAUNCH, WAIT, PREPARE, ADMIT), and `JobWorkflow` loops "read the phase, run
that step's activity". Steps are `JobService` methods wrapped by
`activities.JobActivities`; each opens its own session, re-locks its row and
commits. Nothing about a job lives only in workflow history, so a lost server or
a terminated workflow is recovered from the row.

## Ownership and fencing

A workflow chain owns its row once `job_bind` writes the chain's
`first_execution_run_id` into `workflow_run_id` (stable across
continue-as-new). Every step re-reads the row and does nothing once another chain
owns it, and `job_state` reports DONE to a chain that lost its row. Every step's
session is fenced too: a commit that wrote anything re-locks the row first and
raises `StaleRun` when another chain owns it, so a terminated chain's late
activity can neither nack nor terminalize its replacement's row. A launch also
checks right before `runner.submit` and leaves a runtime it started after losing
the row to the new owner's launch recovery. The dispatcher
starts workflows only for `orchestration='temporal'` rows with no owner
(`ix_job_submissions_needs_workflow`), with `USE_EXISTING` so a repeated start is
a no-op. Rows ingest records as already run (`cli_run_import`, `ingest`) are
`orchestration='external'` and never get a workflow.

## Admission and launch

`admit` is the old tick's count-and-claim under `pg_advisory_xact_lock(0x474521)`:
local lanes against `max_running_jobs`, and every `uses_vm` lane in
`ge_core.lanes` against one `max_concurrent_vms` ceiling (default 100), counted
across every job kind, minus
quota-waiting rows, with Studio lanes and run-group concurrency allocated
jointly and AWS groups acquiring capacity per group; an AWS launch waits up to
10 s for its group's journaled intent before acquiring alone. Only a row whose workflow
marked it waiting (`wait_reason` capacity) is admissible. The dispatcher then
signals `wake` to each admitted job. A workflow launches only a reservation it
just saw admitted; `job_launch` has one attempt, and any other RUNNING row
without a handle goes through `job_recover_launch`, which adopts a handle, waits
while the runtime may be live, fails an exhausted row, or requeues it.

## Waking and timers

Rows are the outbox: an `after_commit` listener in `ge_api.db.session` signals
`wake` to the dispatcher when a job row is added or its status, cancellation,
owner or `available_at` changes. A lost wake costs one fallback pass (30 s for
the dispatcher, 60 s for a waiting job). `available_at` backoff is a workflow
timer; a step that leaves the row unchanged pauses `retry_seconds` before trying
again. Every activity heartbeats, and its heartbeat timeout
(`GE_WORKER_ACTIVITY_HEARTBEAT_SECONDS`, default 120) is how a dead worker's
step moves to another process.

## Task queues

| Queue | Carries | Served by |
|---|---|---|
| `ge-runs.<deployment>` | workflows and activities for `shared` lanes (gcpbatch, awsbatch) | any worker of that deployment |
| `ge-runs-local-<id>` | workflows and activities for `host` lanes (docker, gke) | the worker on that host |
| `ge-runs-control.<deployment>` | that deployment's dispatcher, housekeeping workflows and their activities | one process per deployment (control lease) |
| `ge-dataset-publish` | dataset workflows, image publication and retained signed receipt storage | catalog worker, without a private signing key |
| `ge-runner-images` | runner-image workflow and signing build activity | dedicated trusted runner-build worker |

`Settings.job_temporal` (`TemporalSettings.for_deployment`) derives the shared and
control queues and the dispatcher id from `Settings.deployment`, and each
housekeeping Schedule is `<sweep>.<deployment>`, so any number of stacks (ten
developers and prod) can share one namespace with every run, pass and sweep kept
to its own stack; a startup deletes only its own stale Schedules and the
pre-deployment unsuffixed ones. A job workflow started on an old unsuffixed queue
has no poller after this change, so drain in-flight jobs before deploying it.

`ge_core.lanes.task_queue_for` derives the queue from the lane row. The host
queue's `<id>` is made once and kept in `<runner_work_dir>/.host-queue-id`, so a
hostname change never strands a docker job; `GE_TEMPORAL__LOCAL_TASK_QUEUE`
overrides it.
`WorkerSettings.serves` picks which queues a process polls.

The work-dir flock only sees one host, so a worker that serves `control` also
takes a Postgres session advisory lock keyed by `ge-control:<deployment>`
(`ge_worker.control_lease`) on its own connection, named
`ge-control:<host>:<pid>` in `pg_stat_activity`. A second holder on any host
refuses before it touches Temporal and names the first; a dropped lease
connection stops the worker through `fail_fast`.

## Deployment scope on job rows

`job_submissions.deployment` names the stack that owns a row, stamped from
`Settings.deployment` (`GE_DEPLOYMENT_NAME`, else `environment_name`; revision
`471a1b2c3d4e` backfills `local`). The start pass, cancellation delivery, orphan
reconcile, admission claims, the host-lane running count, the gateway-route and
retry sweeps and image-build recovery act only on their own deployment's rows,
so a localhost that shares the production database never starts, releases or
claims a hosted row. A job workflow that reaches another deployment's worker
ends `stale` at `bind` without acting. A retry or run-group replacement keeps
its source row's deployment, whichever stack creates it. The VM ceiling stays global. `ge-ingest retag-deployment
--from --to [--dry-run]` moves rows between stacks at cutover, and refuses while
any source row is still pending or running, or is a finished image build whose
progress the source has not sealed, since that work is the source stack's; drain
first. The remote-lane reconcile stays global on
purpose: both stacks share one Batch estate.

## Schedules

`schedules.housekeeping(settings)` lists them: gateway-route sweep, log-context
purge, credential refresh and remote-lane reconcile (both every
`reconcile_interval_seconds`; reconcile is not scheduled at 0), task-runtime
index, image-build progress recovery, automatic-retry sweep (every minute, for a source whose own `job_finish`
skipped it while a sibling held its run group; each
job's `job_finish` evaluates its own retry), live-preview sweep, orphan
reconcile, which clears `workflow_run_id` on rows whose workflow is gone so the
dispatcher restarts them, and the vault orphan sweep (`secret-gc`, every
`secret_gc_interval_seconds`, a week by default; not scheduled at 0), which runs
`collect_orphaned_secrets` at most 500 deletes a pass, and the harness release sync
(`harness-release-sync`, every `harness_release_sync_interval_seconds`, an hour by
default; not scheduled at 0), which runs `sync_harness_releases` so a launch's
harness-version freeze pins the newest npm release. Overlap policy is skip. Startup deletes any
housekeeping Schedule no row names, so a sweep the settings turn off stops.

## Errors and history

The activity boundary raises `ApplicationError` with a scrubbed message and the
exception's type and no cause chain, so provider text with a credential never
reaches history; a `StaleRun` is non-retryable. A `WorkerFailFast` inside an
activity stops the worker process so a restart reloads schema state. Payloads
carry identities and non-secret facts only. A recorded history
(`tests/data/job_workflow_history.json`) is replayed on every test run.

## Server

Self-hosted open-source Temporal 1.31.2 on the `ge-dev-temporal` VM, with
history and visibility in `temporal` and `temporal_visibility` on `ge-dev-pg`
through the Cloud SQL Auth Proxy (IAM login). Namespace `ge-dev`, 30-day
retention. The frontend requires mTLS: the API, worker and orchestrator connect
through `ge_api.services.temporal_control.connect_temporal`, which presents the
`GE_TEMPORAL__TLS_*` certificate when set and connects in plaintext otherwise
(the local dev server). See [the server runbook](../runbooks/temporal-server.md) and
[control-plane hosting](gcp-control-plane.md).

## Run groups and retries

The API persists selected tasks, targets, logical attempt slots, and physical
execution lineage. Harbor remains the authority for numeric evaluation metrics.
Agent and verifier failures have different recovery paths; a valid low score is
not an infrastructure retry reason. Source builder failures use
`task_image_build_setup_failed` (`SANDBOX_STARTUP_LOSS`), bounded by the retry
count, spend ceiling, credential identity and execution lineage.

See [run submission](run-submission.md), [outcomes](run-outcome-classification.md),
and the [worker runbook](../runbooks/worker-loop.md).

## Signed runner publications (2026-10-01)

`RunnerImageWorkflow` prepares clean committed runner snapshots on
`GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE` (default `ge-runner-images`), which must
differ from the dataset queue. `RunnerPublicationWorkflow` stays on the dataset
queue so existing retained receipts remain queryable. Its v2 structured result and the live `RunnerPublicationWorkflow`
query both require an Ed25519 builder signature verified against a public PEM
outside Temporal. A namespace client cannot authenticate a forged receipt.
Before inspecting a tag, the build activity checks the provider's configured
repository and its actual request-derived workflow ID. Disabled AWS regions
cannot authorize a destination. Before source execution, the builder accepts its deployed revision or a revision merged into `main` fetched from its trusted origin into writable scratch; it never advances the read-only release checkout. A new phase preparation hold discards a prior
completed build identity; assigning its replacement run preserves the hold's
original deadline. Active-run transport retries retain their exact identity.
Workflow IDs include the public key fingerprint; legacy v1 results and another
signing authority cannot satisfy a new build. The publication workflow remains
running to retain receipts beyond completed-history expiry.

The private PEM is configured only on `ge_orchestrator.runner_main`, which
registers no catalog activities. Production setup must give it a separate host,
Docker daemon and runner-only registry identity; separate processes or users
on catalog Docker do not protect the signer. Catalog registry configuration
must not overlap the GCP runner repository. Missing keys fail as
configuration refusals before evaluation launch attempts. The repeatable
[runner-build setup](../../infra/beast/runner-publications.md) is a one-time deployment
step; subsequent contract changes still trigger automatic builds. This change
contains no production key provisioning or deployment.
