---
type: architecture
title: "AWS Batch Resilience Lane"
description: "Instant EC2 acquisition and unmanaged AWS Batch execution beside GCP, with explicit partial-capacity refusal and durable recovery."
resource: "packages/ge-core/src/ge_core/adapters/aws_batch_runner.py"
tags: [aws, batch, resiliency, execution, capacity]
timestamp: "2026-09-10T01:54:21Z"
status: stable
sources:
  - resource: "docs/implementation/aws-batch.md"
  - resource: "services/worker/src/ge_worker/aws_batch_journal.py"
  - resource: "infra/awsbatch/region/main.tf"
verified:
  by: "controller"
  at: "2026-09-10T01:54:21Z"
  method: "Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP registry refresh evidence: 46 focused tests and one real Docker hostile token-realm fixture passed; no cloud acceptance claimed. GE-265A prior evidence: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. GE-265B integration with main PR289: 151 focused API admission/readiness/CLI tests and 71 AWS lifecycle/provenance/GCP runner tests passed. Source approvals use explicit central digests or same-digest mirrors without catalog alias selection; foreign and stale AWS targets refuse before allocation. Shared task-bound central registry flow and protocol-1 compatibility are preserved. No cloud deployment or live acceptance claimed. Prior evidence: 232b: main merged (PRs 291, 292, 296) into the raised-marker rollback branch; S3AllocationJournal.create rolls back sibling markers when a mark() raises (PR 288); then as before: 233a: main merged after PR 291 (frozen gateway channel); ensure_ready checks every enabled region's runner image once per digest and feeds those labels to provenance without a second read; then as before: 233b: merged main after PR 287 (232a keyless Artifact Registry credentials); ensure_ready keeps the registry-credential step and checks every enabled region's runner image schema once per digest; then as before: 232 conflict resolution preserves GE-265 source builds and registry refresh behavior; pinned google-auth 2.57.0 constructs phase credentials with its default Google STS URL. Prior evidence: ge-265 on-demand source images: resolve_aws_sandbox unions pinned image refs with an accepted task's on_demand Dockerfile base_images (deduplicated across environment and tests roles) before pricing the AWS host, so a shared source base contributes to the disk reservation once, not once per role; a host disk class too small for the resulting resources.disk_gib is refused with 'no AWS estate has the requested CPU and disk host class', a sufficient one accepts and reports the summed disk_gib (test_source_bases_contribute_once_to_aws_disk_reservation, services/api/tests/test_aws_sandbox_preflight.py, parametrized over a 100 GiB refused host and a 200 GiB accepted host reserving 120 GiB); then as before: PR 283 merged main after PR 284 (229d admission and web follow-on); journal schema, migration a5b4c3d2e106 and S3 rollback unchanged; then as before: PR 284 merged main after PR 281 (229c estate follow-on); admission cap, ceiling ordering, disk sizing and accepts_drafts unchanged; then as before: PR 281 merged main after PR 282 (229a runner follow-on); estate CLI recovery and streaming apply unchanged; then as before: 229a follow-on: stop persists retirement (test_stop_persists_retirement_so_aged_out_records_prove_inactive), unknown grader acquisitions stay nonterminal, settled jobs skip reconcile, granted_at and staged_at anchor the deadlines, regional_capacity shares api_concurrency, ensure_ready checks the runner image manifest-schema label via ECR (test_aws_batch_manifest_schema.py) under worker policy v8 (ecr:BatchGetImage, ecr:GetDownloadUrlForLayer simulated allowed); then as before: PR 248 review round three: released intents prove inactivity in runtime_state (test_released_allocations_without_a_handle_prove_inactivity); CAS conditional writes retry ConditionalRequestConflict (test_aws_s3_storage.py); the lane slot ceiling refuses oversized AWS groups (test_aws_physical_slots_are_capped_by_the_lane_ceiling); plan-only never applies the bootstrap plan; policy v5 grants GetSecretValue on ge/awsbatch/*/grader-* fenced by region (simulate-principal-policy: grader allowed, agent and us-west-2 denied); then as before: PR 248 live rerun under the fenced worker policy: the first rerun (job ee83a4c0) was refused because v3 granted ec2:CreateFleet on fleet/* only while an instant fleet is also authorized against instance/*; policy v4 adds instance/* to AcquireManagedFleets and fences TerminateInstances by region (plan {update:1,no-op:8}, DryRun CreateFleet as ge-awsbatch-worker returns DryRunOperation, simulate-principal-policy allows home region and denies us-west-2 and an unmanaged tag); reconcile settles retired intents as released, describes before terminating and continues past one failing allocation (test_aws_batch_reconcile.py, test_aws_fleet_client.py); a rejected CreateFleet is logged at ERROR and fails the job with the AWS error code (test_a_rejected_fleet_request_is_logged_and_carries_its_aws_code, test_a_denied_fleet_request_fails_the_job_with_the_aws_code); second rerun job d648853a succeeded (agent i-0793d51490cbd7125, grader i-0b1143ec0d888e287, trial batch_attested, hosts terminated); then as before: PR 248 review round one: worker policy denies the state bucket and fences CreateFleet/RunInstances by estate region, launch template and ge:managed request tag (iam simulate-principal-policy: allowed in home region, implicitDeny for foreign region, unmanaged tag, foreign template); runtime_state trusts durable termination once AWS records age out; S3 create retries 409; expired group deadlines are not inherited; worker-profile checks the existing profile's account; phase roles may abort multipart uploads and the bucket expires incomplete parts after one day; then as before: live single-job acceptance in account 076463784618 / us-east-2 (job 3d6369e4, nop on agencybench/code-scenario1, both phases SUCCEEDED, trial batch_attested, hosts terminated) plus focused suites: packages/ge-core/tests/test_aws_*.py, services/api/tests/test_aws_sandbox_preflight.py, test_run_groups_api.py, services/worker/tests/test_aws_*.py; Terraform validate on both modules; quotas read only Incoming main evidence: 232 follow-up Compose-tag correction: 93 focused network/resource/AWS admission tests passed; six unrelated reset/override cases failed before repair. SafeLoader permits only Compose reset/override tags, checks original network payloads, then applies resets for sizing. Cyclic aliases refuse and shared aliases retain bounded traversal. Focused Ruff/mypy and OKF checks; no Docker or cloud execution in this correction. Retained-role and immutable-size evidence remains in the preceding review record."
  status: pass
stale_after: "2027-03-08"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/run-submission.md"
  - "okf/runbooks/worker-loop.md"
  - "okf/architectures/content-addressed-storage.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
covers:
  - "packages/ge-core/src/ge_core/harbor/compose_networks.py"
  - "packages/ge-core/src/ge_core/harbor/source_environment.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "packages/ge-core/src/ge_core/source_token_channel.py"
  - "packages/ge-core/src/ge_core/models/sandbox_images.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
  - "infra/gcpbatch/aws_registry.tf"
  - "docs/implementation/central-image-registry.md"
  - "packages/ge-core/src/ge_core/aws_batch/*.py"
  - "packages/ge-core/src/ge_core/adapters/aws_batch_runner.py"
  - "packages/ge-core/src/ge_core/adapters/s3_storage.py"
  - "packages/ge-core/tests/test_aws*.py"
  - "services/api/src/ge_api/db/tables/aws_batch.py"
  - "services/api/migrations/versions/20260905_*aws*.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
  - "services/worker/src/ge_worker/aws_batch_journal.py"
  - "services/worker/tests/test_aws*.py"
  - "infra/awsbatch/**"
  - "scripts/aws*.py"
  - "packages/ge-core/src/ge_core/config.py"
  - "packages/ge-core/src/ge_core/adapters/factory.py"
  - "packages/ge-core/src/ge_core/harbor/batch_evidence.py"
  - "images/batch-runner/Dockerfile"
  - "scripts/build_batch_runner_image.py"
  - "services/api/tests/test_aws_sandbox_preflight.py"
---

# AWS Batch resilience lane

## State and boundary

The lane runs in AWS account `076463784618`, home region `us-east-2`, and passed
a live single-job acceptance on 2026-09-08 (agent and grader phases on fresh
hosts, trial `batch_attested`, hosts terminated). The application switch is
**off by default**; the estate CLI exports a disabled configuration and the
operator enables it deliberately. The first account was suspended after
automated quota and region requests, so this lane reads quotas and never
requests them, provisions one region, and opens no support cases.

The provider is one row in the execution-lane registry
(`ge_api.services.run_group_lanes.EXECUTION_LANES`) beside Docker and GCP: the
readiness endpoint, the CLI `--sandbox` choices and the launcher radios all
render that registry, and `sandbox.provider = "awsbatch"` is validated against
it. AWS credentials belong to the platform (`ge-awsbatch-worker`, a
Terraform-owned least-privilege identity); model credentials retain Harbor's
separate agent/judge channels. The worker's default environment cannot be AWS.

## Acquisition and execution

The API freezes task-derived CPU, memory and disk requirements. An AWS run group
creates one physical job for each task/target/sample slot, each with one Harbor
target and one attempt; the group read model still summarizes children by task
while logical slot lineage identifies every physical execution.

Absent `run.parallelism`, every requested execution is eligible together, and
the lane's slot ceiling (`GE_AWSBATCH__MAX_GROUP_SLOTS`, 128 by default) refuses a
group whose physical executions would exceed it before any job exists. A
positive explicit limit creates deliberate waves. AWS dispatch uses its own
per-tick cap (500 by default), independent SQL sessions with bounded parallel SDK
work, and one persisted acquisition deadline for the initial group. The single-task
jobs endpoint accepts exactly one AWS execution; run groups fan out.

Regional inspection reads applied standard On-Demand vCPU quota, observed usage,
CPU/memory/architecture compatibility, zones, subnet addresses and instance-type
offerings; the instant `CreateFleet` result is the capacity guarantee. Before the
fleet call PostgreSQL commits allocation intent (serialized per job with advisory
locks, never by locking the job row the polling worker holds) and S3 receives its
mirror. Another region may be tried only for a confirmed shortfall inside the
original 30 s window; unknown outcomes never authorize another acquisition.

An acquired host has five minutes to start Harbor. Unmanaged agent/grader pools
exist for 2, 4, 8, 16 and 32 vCPUs; a job reserves the whole host, and GE grants
execution only after validating the ECS host, claiming its single-use lease and
draining it. The grant is written to `control/jobs/<job>/<phase>/grant.json`,
which the runtime polls; the phase roles therefore need `s3:ListBucket` over the
`control/` and `inputs/` prefixes as well as their own, or S3 answers a missing
object with 403 rather than 404. Agent and grader run on separate fresh hosts;
S3 carries hash-checked bundles and phase evidence; image aliases resolve to
immutable central Artifact Registry digests recorded by ingest.

## Refusal, cancellation and recovery

Capacity and startup refusals are typed retryable system failures in the shared
retry-policy registry (`capacity_unavailable`, `grader_capacity_unavailable`,
`startup_timeout`), bounded by the group's frozen automatic-retry budget exactly
like every other provider; a zero budget leaves them to the operator, whose retry
keeps logical lineage and frozen resources in a new physical job.

Batch SubmitJob has no idempotency token, so GE persists submission intent first,
discovers an interrupted submission across ListJobs pages and adopts a canonical
id. Cancellation revokes the grant and stops known jobs and owned instances, and
requires provider evidence of inactivity. The reconciler scans allocation intent
and known handles for orphaned hosts, unused reservations and per-job secrets;
host shutdown is also scheduled on the host itself. An intent is settled as
`released` once every host it names is retired, so the next sweep never
re-terminates it; the fleet client describes hosts before terminating and skips
ids EC2 has already forgotten; one failing allocation is logged and counted in
the sweep report without stopping the others. A CreateFleet request AWS rejects
outright (a `ClientError`, for example `UnauthorizedOperation`) is logged at
ERROR with the allocation id and fails the job with that AWS error code as its
`failure_reason`, distinguishable from `startup_timeout`. A job with no durable handle whose
allocation intents are all `released` is inactive, so lease recovery can fail
or retry it instead of heartbeating forever.

## Provisioning

`scripts/aws_batch_estate.py` reads the account from STS and threads it into
Terraform and the exported configuration. `global` bootstraps the private,
versioned, encrypted state bucket with local state and migrates it, then applies
the EC2 Fleet service-linked role and the worker identity; `plan`/`apply` manage
one region at a time behind a saved plan whose summary is printed and refused if
it names a quota, support or foreign-region resource; `outputs` exports the
application configuration (disabled) with the mirrored task-image map;
`worker-profile` issues the worker's single access key into `~/.aws`. Runtime and
egress images are built on beast and mirrored from Artifact Registry with
`scripts/aws_batch_images.py`. Deployed identifiers, digests, timings and spend are
in the implementation ledger.

Open work: credentialed-agent, cancellation and restart acceptance on this
account; the per-job (rather than per-phase) IAM boundary; further regions only
on explicit request.

## Central registry transition (232)

The additive credential layer defines phase-role WIF, a repository-reader
service account, and a dedicated ECS execution role for a short-lived registry
secret. The worker refreshes under a shared PostgreSQL advisory lock before
submission and during reconcile. See `docs/implementation/central-image-registry.md`.
The runtime now stages central task and sidecar references with phase-role WIF,
checks the runner schema through OCI, and gives ECS its separate execution-role
registry secret. ECR cleanup remains the next layer; live acceptance is pending.

AWS central-registry admission restricts enabled estates to federation-authorized
regions, freezes aliases through the accepted task version's image bindings, and
checks digest liveness for single and grouped submissions. Missing or ambiguous
bindings refuse admission; publish and review a version with an explicit central
digest instead of changing a previously accepted task's image identity.

## Late registry runtime review corrections (232 follow-up)

The original ECS execution role keeps its ARN and permissions for retained job
revisions: Batch log-stream creation/writes, the dedicated registry-token secret,
and ECR authentication plus reads scoped to this account and region's
`ge-awsbatch` repository. Choosing a central runner or clearing desired runner
inputs does not prove these older revisions have drained. Retirement belongs to
the estate cleanup layer after retained consumers are accounted for.

New central job definitions select a distinct registry execution role with only
scoped log-stream writes and the registry-token secret. Legacy definitions retain
the original role. Three mocked Terraform transitions check legacy, central and
empty desired configurations, including retained ECR permissions and distinct
role selection. No live IAM update was performed.

AWS disk admission selects recorded image sizes through the accepted task's
`TaskEnvironmentImage` bindings, matching its frozen image selection. A newer,
smaller catalog image under the same alias cannot shrink an older task version's
reservation. The regression binds a 50 GiB image, adds a newer small image, and
still reserves 120 GiB; a 100 GiB estate refuses before allocation. Unknown sizes
remain best-effort zero. Immutable ancillary references need no mutable task
binding: sizes inspected under an exact pinned reference remain valid even when
Docker's first RepoDigest names another registry copy. Repository/alias fallback
requires the requested resolved digest. Duplicate content evidence contributes
its maximum recorded size once; a newer alias at a different digest cannot shrink
or inflate the reservation. Pinned Compose and approved source-base regressions
exercise the actual image-inspection parser and the 100/200 GiB admission cases.

Task-authored Compose must use default managed bridge definitions and attachment
options. Admission and `SourceDockerEnvironment.start` reject `network_mode`,
custom/external network definitions, nondefault attachment options, includes,
and extended services. Both phase directories and direct runtime extra overlays
are checked before starting or building. This keeps task runtime networking on
bridges covered by the host's pre-DNAT metadata deny rule while preserving the
trusted runner's `docker0` access.

These tests establish Compose rejection at the admission and runtime boundaries.
BuildKit's build-time network isolation arrived separately through
[PR #298](https://github.com/davidbzyk/general-environments/pull/298) and is preserved
by the main merge. This follow-up makes no live metadata-isolation or source-build
security acceptance claim.

`extra_docker_compose` is a Harbor trial/job environment setting, not a task.toml
environment field. The accepted-task API rejects this extra sandbox input and its
generated job configuration does not include environment overrides. There is no
accepted-task overlay field to validate during AWS admission; direct Harbor callers
retain the explicit extra-overlay check before startup.

## Immutable source dependencies (GE-265B)

Source tasks use their reviewed dependency digests without catalog alias lookup.
Admission permits an explicitly configured mirror only for that approved content
and requires the selected target to be in the configured central registry before
allocation. Placement and grader relocation preserve the frozen reference.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

The AWS grader transition preserves protocol-1 and protocol-2 manifests for in-flight shared-image jobs while new submissions emit protocol 3. Legacy source jobs must be drained before rollout; old frozen runner images cannot enforce the new source approval boundary.


## Isolated source-build networking (GE-265A)

Source-build phase manifests stage only the trusted egress helper with host Docker. Approved task dependencies and image-only services are imported through isolated BuildKit, then exposed as disposable local tags. Agent and grader enforce the same independent build policy on their separate VMs; rollout still needs provider-specific metadata/private-service evidence.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or AWS/local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. AWS source phases refresh repository pull tokens through a private expiring file
owned by the trusted phase process; ECS/WIF credentials do not enter Harbor.
Only approved dependencies at the bootstrap registry origin enable this channel.
Every recipe/import validates its host and expiry before copying the token into
the private Docker config. Renewal failure cancels Harbor and fails the phase;
all exit paths remove the file outside uploaded artifacts. Shared, scratch and
public-only tasks create no channel. Local authentication remains unchanged.


## Compose tag compatibility at network preflight

Network validation accepts Docker Compose's `!reset` and `!override` tags on
unrelated fields. It checks the original tagged payload before applying resets,
so tags cannot conceal forbidden `network_mode`, custom bridges or external
networks. AWS resource sizing consumes that same validated document: resetting a
resource field restores its existing default rather than sizing the discarded
payload. Other custom YAML constructors remain forbidden; recursive aliases and
excessive nesting refuse, while shared aliases are traversed once per view.

This is a bounded network-preflight and sizing correction. Source-image policy
parsing and Docker Compose's own merge execution remain their existing owners;
it does not add general source-policy support for tagged documents. The tested
boundaries include default Compose files and direct Harbor extra overlays.
See Docker's [Compose merge reference](https://docs.docker.com/reference/compose-file/merge/)
for the reset and replacement semantics.
