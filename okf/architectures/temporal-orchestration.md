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
timestamp: "2026-10-10T13:50:46.220869+00:00"
status: stable
sources:
  - ".notes/Research/sandbox-providers-and-byok.md"
  - "okf/architectures/dataset-loading-pipeline.md"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - "okf/architectures/run-submission.md"
verified:
  by: "claude/repo-evals-import"
  at: "2026-10-10T20:30:00Z"
  details: "Repo imports (2026-10-10): the control queue's worker now also serves RepoImportWorkflow, started by POST /repo-sources/{id}/imports; the paragraph on the kinds of work names it. Earlier: Attestation only (repo sources, 2026-10-10): dataset-loading-pipeline.md and run-submission.md, which this note depends on, gained only an attestation stamp; nothing this note describes changed."
  method: "Repo imports (2026-10-10): read 'One server, three kinds of work' against worker main.py and temporal_control.start_repo_import and added the lines; the rest was not re-read. Earlier: Repo sources (2026-10-10): the dependency change is a frontmatter stamp with no body edit. Not re-read otherwise."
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
  - "services/api/src/ge_api/db/tables/runner_preparation.py"
  - "infra/temporal/**"
---

# Temporal and Worker Orchestration

## One server, three kinds of work (source checked 2026-09-25)

Every evaluation job (`harbor_run`, `validity_gate`, `trial_analyze`,
`image_build`) runs as one `JobWorkflow` with id `job-<job_id>`. A singleton
`JobDispatcherWorkflow` per deployment (id `job-dispatcher.<deployment>`) starts those workflows, delivers
cancellation, and admits capacity. Its start pass skips any row on a lane the deployment's allowlist
(`GE_RUNNER__ALLOWED_LANES`) leaves out, so the row stays unowned. Housekeeping runs as Temporal Schedules.
The deployment's control queue also serves `RepoImportWorkflow` (id `repo-import-<import_id>`), which the API
starts per repository import to read its task folders one activity each (`okf/architectures/repo-imports.md`). The
orchestrator runs `DatasetPublishWorkflow`, `DatasetImagesWorkflow`,
`CatalogSyncWorkflow`, `ImageLivenessWorkflow` and `RunnerPublicationWorkflow`
on the dataset task queue, shared by every deployment on the namespace. A
dedicated trusted runner-build worker serves `RunnerImageWorkflow` on the separate
runner-image task queue. Production installs that worker as `ge-runner-image-builder`
on the existing `ge-dev-temporal` VM, with short-lived controller impersonation
from the VM's metadata identity. Macs serve local development only; production
services, credentials and release automation must work with every Mac offline.
The catalog worker refuses private signing configuration.
`CatalogSyncWorkflow` and `ImageLivenessWorkflow` answer calls the API waits on
(catalog sync, the submit-time registry probe), so the API never reads beast's disk. The earlier `RunWorkflow` stub is deleted.

`RunnerImageWorkflow` deduplicates demand-driven preparation by provider,
repository and toolchain contract. It reuses a verified publication or builds
from authorized Git bundles on a fresh managed Cloud Build worker. The trusted controller verifies the pushed digest and signs locally. The evaluation job retains its exact
run ID while waiting in PREPARE; a cancelled job never cancels the shared build. A late joiner may replace an execution-timed-out run within its own original 45-minute hold budget; activity and application failures remain terminal.
The activity has three attempts and a 45-minute overall ceiling. See
[runner image readiness](run-submission.md#runner-image-readiness-2026-10-01).
Its generation-fenced build slot remains global across controllers. Daily cost
ceilings are opt-in through [builder configuration](../../infra/beast/runner-publications.md#build-admission-and-aggregate-limits); retry attempts are not a daily quota.

Local jobs and dataset workflows remain on the local Temporal server. When
`GE_RUNNER_PUBLICATION__TEMPORAL` is set, runner preparation requests, exact build
results and retained receipt queries use that separate production connection.
No Mac signer is needed. Without the override, production uses its existing
hosted connection. Drain outstanding runner preparations before changing the
publisher endpoint or namespace; saved exact runs remain on their original server.
See [local publisher configuration](../../infra/runner-builder/README.md#local-development-uses-the-production-publisher).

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

`admit` is the old tick's count-and-claim under
`pg_advisory_xact_lock(hashtext(current_database()), 0x474521)`:
local lanes against `max_running_jobs`, and every `uses_vm` lane in
`ge_core.lanes` against one `max_concurrent_vms` ceiling (default 100), counted across every job kind, minus
quota-waiting rows, with Studio lanes and run-group concurrency allocated
jointly. Only a row whose workflow
marked it waiting (`wait_reason` capacity) is admissible. The dispatcher then
signals `wake` to each admitted job. A workflow launches only a reservation it
just saw admitted; `job_launch` has one attempt, and any other RUNNING row
without a handle goes through `job_recover_launch`, which adopts a handle, waits
while the runtime may be live, fails an exhausted row, or requeues it.

A pending bootstrap-image lane row needs a completed preparation marker matching the SQL-selected deployment/environment policy and a verified immutable digest before capacity, Studio or group admission. `job_state` moves legacy owned rows without that proof back to PREPARE. Host-driven Harbor lanes retain their VM ceiling without this gate. An already-compatible image records its checked digest without starting a build; a built image retains its exact publication run. A job-local adapter rechecks that digest before launch. A worker-local publication-key fault waits for a selected worker and refunds an unstarted launch’s charged attempt. Mismatched policy-aware workers preserve the selected generation’s proof, exact run and permanent error while waiting within the original 45-minute budget.

The stored preparation identity includes the full configured runner reference. Explicit reference rotation invalidates queued proof; an unchanged reference keeps its exact digest even if its mutable tag moves. Actual Temporal build identities stay unchanged for publication deduplication. Missing policy blocks preparation and admission without discarding retained proof.

Queued rows share one readiness probe per runner and image reference, including recovered digests and completed publications. They return a transient wait while it runs, releasing their activity slots. A completed probe's task-local digest and reasons expire twenty seconds after completion if no look consumes them. First consumption starts a one-second sharing window; later cache hits do not extend it. Running phases await fresh metadata. Shutdown cancels and gathers background probes before closing runner transports, and rejected candidates never change the shared adapter.

RUNNING GCP rows paused for runner preparation occupy no global VM slot when the active phase has no Batch job or reservation. Admission counts overlapping quota and preparation holds once, while run-group concurrency continues to count the RUNNING trial. A live job or unreleased reservation still occupies capacity.

An idle phase reacquires its VM slot under the same admission advisory lock before resumed placement. The worker commits `runner_preparation_slot_acquired_at` on the active phase before provider allocation; quota and preparation holds carrying that marker remain counted once. A fresh ownership read checks the exact committed phase handle after each checkpoint without holding the job row lock through provider calls. The adapter repeats the existing checkpoint before saving create intent and after that save, immediately before Batch creation, so committed cancellation or ownership changes prevent the create. Cancellation arriving after a create begins uses the existing accepted-job recovery and cancellation path. Image waits and confirmed no-allocation quota waits release the marker without resetting the original placement, quota or preparation clocks. Uncertain provider creates retain the slot for accepted-job recovery and the existing bounded placement lifecycle. Terminal rows hold no capacity. Phase-capacity inspection and serialization belong to the provider adapter; an adapter lacking that optional capability fails preparation if its idle row was deducted from capacity, while ordinary allocated handles remain counted.

A phase preparation failure is committed under the owning workflow fence before provider cancellation. The activity then re-locks ownership before that side effect; a replacement owner prevents cancellation. A later cancelled provider handle is classified as preparation failure only when the durable preparation cause exists.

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
| `ge-runs.<deployment>` | workflows and activities for `shared` lanes (gcpbatch) | any worker of that deployment |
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
`WorkerSettings.serves` picks which queues a process polls. Only a process that serves
`host` resolves the host queue, so the hosted VM (`["shared","control"]`) writes no id
file; a host-lane row it sees is left unowned with a warning naming the lane
(`task_queue_for` raises for a host lane with no host queue).

The work-dir flock covers the host queue only (2026-10-05). A worker that serves `control`
takes a Postgres session advisory lock keyed by `ge-control:<deployment>`
(`ge_worker.control_lease`) on its own connection, named
`ge-control:<host>:<pid>` in `pg_stat_activity`. A second holder on any host
refuses before it touches Temporal and names the first; a dropped lease
connection stops the worker through `fail_fast`.

The control holder publishes `runner_preparation_policies` before serving activities and before admission. Publication uses that same lease connection, checks that its backend still holds the lock, and serializes writes with heartbeat and release. Shared workers read the selection and cannot publish their local configuration over it.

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

`schedules.housekeeping(settings)` lists them: gateway-route sweep (which also deletes the
gateway entries of revoked own-key logins and of replaced keys, `sweep_stale_login_models`), log-context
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
harness-version freeze pins the newest npm release, and the user model listing
(`cli-model-listing`, every 30 s), which runs `list_cli_models`: on the main VM it
lists the sign-ins users asked for with the CLI its image baked, elsewhere it
claims nothing, and the round registry (`round-registry`, every 5 minutes), which
runs `register_completed_rounds` to give each complete community round a stored id
(run-outcome-classification.md). Overlap policy is skip. Startup deletes any
housekeeping Schedule no row names, so a sweep the settings turn off stops.

## Errors and history

The activity boundary raises `ApplicationError` with a scrubbed message and the
exception's type and no cause chain, so provider text with a credential never
reaches history; a `StaleRun` is non-retryable. A `WorkerFailFast` inside an
activity stops the worker process so a restart reloads schema state. Payloads
carry identities and non-secret facts only. A recorded history
(`tests/data/job_workflow_history.json`) is replayed on every test run.

Local-lane image staging runs in the worker's launch, and its `LocalImageUnavailable`
(including `ImagePlatformUnavailable`) fails the job as `environment_image_unavailable`
without retry (`ge_worker.service`); no workflow or activity contract changed.

## Server

Self-hosted open-source Temporal 1.31.2 on the `ge-dev-temporal` VM, with
history and visibility in `temporal` and `temporal_visibility` on `ge-dev-pg`
through the Cloud SQL Auth Proxy (IAM login), which resolves Google's APIs through the
VM's own resolver: Tailscale joins with `--accept-dns=false`, because on 2026-10-03 a live
migration wedged `tailscaled`, whose MagicDNS was then the only resolver, and the proxy
lost `sqladmin.googleapis.com` until DNS was restored. Namespace `ge-dev`, 30-day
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

An agent time limit with completed, error-free grading retains its earned score.
Ingest clears the effective timeout error, so the worker keeps Harbor's successful
terminal result; proven no-model-call and incomplete-grader attempts still fail.

See [run submission](run-submission.md) (its "Where run files live" section maps which
bucket holds a job's trees, wheels and `jobs/` state), [outcomes](run-outcome-classification.md),
and the [worker runbook](../runbooks/worker-loop.md).

Experimental Skill2Env conversions retain phase objects outside the Harbor run
purge. Their controls stay under the plugin prefix; their runner wheels use the
shared CAS. The storage map documents this distinction; no conversion purge or
hosted admission is introduced by the phase adapter.

## Signed runner publications (2026-10-01)

`RunnerImageWorkflow` prepares clean committed runner snapshots on
`GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE` (default `ge-runner-images`), which must
differ from the dataset queue. `RunnerPublicationWorkflow` stays on the dataset
queue so existing retained receipts remain queryable. Its v2 structured result and the live `RunnerPublicationWorkflow`
query both require an Ed25519 builder signature verified against a public PEM
outside Temporal. A namespace client cannot authenticate a forged receipt.
Before inspecting a tag, the build activity checks the provider's configured
repository and its actual request-derived workflow ID. Before source execution, the builder accepts its deployed revision or a revision merged into `main` fetched from its trusted origin into writable scratch; it never advances the read-only release checkout. A matching verified digest and exact publication run survive a new registry hold; assigning a replacement run preserves the hold's original deadline. Active-run transport retries retain their exact identity.
Workflow IDs include the public key fingerprint; legacy v1 results and another
signing authority cannot satisfy a new build. The publication workflow remains
running to retain receipts beyond completed-history expiry.

A `record` signal for another publication identity leaves the current receipt unchanged; later valid signals and queries continue. Consumers still verify signatures outside the workflow.

The private PEM is configured only on `ge_orchestrator.runner_main`, which
registers no catalog activities. Production uses the existing Temporal host,
separate from catalog Docker, and a runner-only controller identity. It has no
local Docker daemon; the CLI only inspects registry data. Selected-source
execution remains on fresh Cloud Build workers; separate users on catalog
Docker would not protect the signer. Catalog registry configuration
must not overlap the GCP runner repository. Missing keys fail as
configuration refusals before evaluation launch attempts. The repeatable
[runner-build setup](../../infra/beast/runner-publications.md) is a one-time deployment
step; subsequent contract changes still trigger automatic builds. An explicitly configured controller account must differ from the managed-build
account. Signer boot fetches its two existing Secret Manager halves at explicit matching versions before polling.
Contract changes fetch reviewed source into build scratch without updating the
signer application. Rare signer updates use an attended installer with readiness
and checkout/unit rollback; the earlier application release timer is removed.
Installing a different revision keeps current and preceding managed checkouts
and removes older registered revisions. Reinstalling the active revision skips
worktree removal, so older registered checkouts remain. Both cases prune the uv
cache; cleanup failures warn without disrupting activation.
The Temporal host blocks the Temporal/UI Unix user from metadata TCP except DNS,
while the separately owned Cloud SQL proxy and signer retain credential refresh;
see [host installation and recovery](../../infra/runner-builder/README.md).

The attended installer normalizes known_hosts to root:ge-runner-builder mode 0640
and creates non-secret Git checkouts and environments under umask 022. Private
keys stay mode 0600; the service can read and execute deployment files but not write them. The same setup repairs existing restrictive deployment files before environment setup; nested links to outside files retain their targets' permissions.

Benchmarks populated through [owned-version append](../datasets/custom-benchmarks.md#owned-generated-tasks) use this run-group and job path.

Owner-confirmed Harbor run deletion is separate from conversion cleanup. Retained
regrade sources, recoverable group results and public canonical scores are
ineligible; imported snapshot tombstones block reads before storage access. See
[owner deletion and CAS cleanup](run-submission.md).

## Skill2Env durable conversions

Skill2Env jobs use the existing JobWorkflow prepare/admit/launch/poll/terminalize phases rather than a browser-bound subprocess. The worker prepares the frozen source request, uses the configured plugin runner, reconciles native auth rotation, and imports trusted validated candidates at terminalization. Page navigation leaves work running; cancellation shuts down the active phase. Shared phase admission and image preparation are integrated; hosted conversion still needs a live acceptance run. See [Skill2Env lifecycle](skill2env-authoring.md).

Invalid native login rotation preserves saved auth and releases the channel so
terminal status and cancellation can proceed; transient vault failures remain
retryable. The refresh sweep excludes only running native-auth conversion bindings; pending
bindings remain eligible for refresh. Channel release retries independently after
publication, and workflow ownership fences plugin progress and credential writes.
Creation import retries retain completed runner results without another paid
launch. Kind-specific readiness is checked before claims, and each resource
reconciler uses the environment declared by its plugin while preserving known
jobs across deployments. Shared phase admission is integrated; hosted Skill2Env acceptance remains
pending a real conversion through the app.

Skill2Env creation phases now use the existing JobWorkflow reservation and runner-preparation service. Generation and validation have separate selected image policies under `gcpbatch/skill2env/`; default image preparation uses the ordinary GCP Batch image and publication authority, while explicit phase overrides use the conversion image authority. The trusted Batch launch selects the converter module through the common bootstrap. Phase launches recheck the owned job and selected image before Batch creation. This binding adds no Temporal workflow or infrastructure resource.

## Studio settings reservation (2026-10-07)

API-initiated Studio loads reserve the endpoint before waiting for running trials.
The worker admission pass holds new jobs on that endpoint until the reservation
clears or expires. The shared admission transaction lock serializes reservation
creation with count-and-claim. Endpoint lock acquisition is nonblocking under this
lock; DNS, secret lookup and model loading run in the background task.

Supplied Skill2Env projects add no workflow or queue. The frozen generation request carries the public repository, target and optional comparison commit, and assignment. The existing phase engine acquires the checkout and retains its original tree in shared CAS; Temporal still carries job identities rather than repository contents.

## Inline submission controls

The web forms group existing inputs under Agent, Grading and Execution. These are presentation groups; the submission payload and workflow admission remain the same for Docker and GCP Batch. See [run submission](run-submission.md#inline-launch-presentation).
