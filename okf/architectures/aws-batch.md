---
type: architecture
title: "AWS Batch Resilience Lane"
description: "Instant EC2 acquisition and unmanaged AWS Batch execution beside GCP, with explicit partial-capacity refusal and durable recovery."
resource: "packages/ge-core/src/ge_core/adapters/aws_batch_runner.py"
tags: [aws, batch, resiliency, execution, capacity]
timestamp: "2026-10-02T15:30:41Z"
status: stable
sources:
  - resource: "docs/implementation/aws-batch.md"
  - resource: "services/worker/src/ge_worker/aws_batch_journal.py"
  - resource: "infra/awsbatch/region/main.tf"
  - resource: "packages/ge-core/src/ge_core/live_relay.py"
  - resource: "packages/ge-core/src/ge_core/live/vm.py"
  - resource: "packages/ge-core/src/ge_core/aws_batch/objects.py"
  - resource: "packages/ge-core/src/ge_core/batch_scratch.py"
verified:
  by: "codex/runner-preparation-aws-stack"
  at: "2026-10-02T15:30:41Z"
  details: "Terraform 1.16.4 pin (2026-10-01): the Provisioning section names the exact core pin for both awsbatch roots."
  method: "AWS adoption source review (2026-10-02): Verified runner adoption re-read against _adopt_publications, _phase_definition, _submit_phase and _advance, AwsPhaseRecord preparation clocks, and the scoped registration policy. ACTIVE definitions are paged on each launch and uncertain acquisitions await released journal proof; no AWS live validation or deployment claimed. Earlier: Sonnet IAM follow-up (2026-10-02): global registration grant is derived from configured runner repositories, restricted to immutable images and nonprivileged containers, and omitted for empty estates. Estate CLI unit and Terraform mock-policy regressions fail before and pass after; no live AWS changes. Conflict source review (2026-10-02): preserved the merged Terraform 1.16.4 documentation and runner preparation claims. Read the exact pin in mise.toml, Makefile and Terraform required_version; config.py adds only runner queue/publication settings while MeterSettings and gateway routing are unchanged. No live infrastructure or deployment verification claimed. Terraform 1.16.4 pin (2026-10-01): one sentence on the core pin, read against the required_version lines, mise.toml, mise.lock and the Makefile. Earlier: PR599 fresh resolution and publication visibility (2026-10-02): read all three refresh resolution boundaries in GCP, AWS and compatible_publication, plus the worker post-adoption reason predicate and unchanged original deadline. Missing fresh capability cannot release a hold; only the exact returned missing digest or probe-only reasons retain completed publication validation. Source verification; no new cloud or deployment acceptance claimed. Earlier: PR599 exact bootstrap guard source verification (2026-10-01): read provider_reason, expected_entrypoint, AWS _adopt_publications and GCP _wrong_provider; 48 regression cases failed before and three targeted suites pass 368 tests after. Ordinary metadata error tolerance and fresh fault holds are preserved. Source verification only; no deployment or live acceptance claimed. Earlier: PR599 fresh AWS evidence (2026-10-01): read contract_reasons, _adopt_publications and provider_reason fresh branches, selected manifest HEADs and local refusal snapshots; eleven regressions failed before and the provenance suite passes 56 tests after. Ordinary cached readiness retains its established tolerance. No live AWS VM run is claimed. Earlier: Runner provider guard (2026-09-30): one sentence says the awsbatch build publishes to aws-batch-runner by default (PROVIDER_REPOSITORIES); re-read against build_batch_runner_image.py. Earlier: In-process Cloud SQL (2026-09-30): test_aws_configuration_admission.py's lifespan test now passes a database_url (the lifespan requires one) and its listener fake takes keyword args; the invalid-estate behavior it asserts, and this note's account of it, are unchanged. Earlier: In-process Cloud SQL (2026-09-30): test_aws_configuration_admission.py's lifespan test now passes a database_url (the lifespan requires one) and its listener fake takes keyword args; the invalid-estate behavior it asserts, and this note's account of it, are unchanged. Earlier: Parity switches (2026-09-30): the allowlist section now names the VM's gcpbatch-plus-awsbatch lanes and the Provisioning section the VM's copy of the worker key and its registry pull grant; read against env.example, startup.sh, compose.yaml, main_vm.tf, deployment_switches.py, job_logs.py and registry_credentials.py. Earlier: Test audit (2026-09-29): packages/ge-core/tests/test_aws_batch_models.py, covered by this note's test_aws*.py glob, was deleted; its two tests asserted a pydantic default and a read-back of an assigned field on RegionalCapacity, which this note does not describe (grep for RegionalCapacity finds nothing). Nothing this note documents changed. Earlier: No local task data (2026-09-29): resolve_aws_sandbox reads admission_view and takes no bundle_root; re-read against sandbox.py _aws_admission and aws_batch/resources.py; test_aws_sandbox_preflight.py and test_no_local_task_data.py green. Earlier: Benchmark imports accepted (2026-09-28): AWS admission still takes accepted tasks only, and benchmark imports now land accepted, so the imported corpus is admissible (principal decision); re-read against sandbox.resolve_aws_sandbox. Earlier: Main VM layer 1 (2026-09-28): the factory now builds a kms secret store too; the AWS runner never receives it (per-job secrets are Secrets Manager grants); re-read against adapters/factory.py build_services and aws_batch/runner.py. Earlier: Invite friends (2026-09-25): read against run_group_lanes.lane_readiness, config.py and scripts/build_batch_runner_image.py; test_build_batch_runner_image_script (14) and lane readiness tests green. Earlier: Runner code per job (2026-09-23): the automatic image preparation section now describes the bootstrap installing the worker's wheels from s3://<bucket>/inputs, _submit_phase passing GE_CODE_STORE/GE_CODE_WHEELS, and ensure_ready refusing a differing or unlabelled image; the build paragraph says only catalogsync bakes ge-core; re-read against aws_batch_runner.py, image_schema.py, the Dockerfile and build_batch_runner_image.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): config.py gained two top-level Settings fields, harness_versions_enabled (default off) and harness_version_window (default 20), for the harness version picker; re-read the settings this note documents, none of them changed. Earlier: Ticket 459 (2026-09-22): s3_storage.py's `ObjectStorage` (the general CAS port this lane's bundles and phase evidence use, not the `S3NamedObjectStore` control-plane objects this doc otherwise discusses) gained `stat` and `delete`, one object by digest, for the new `content-store-sweep` command to reclaim a purged run's tree; re-read against s3_storage.py and this doc's AWS-specific claims (acquisition, live publication, retained logs) -- none of them changed. ge-core aws-s3-storage suite (11 passed), ruff and mypy clean. Earlier: Ticket 450 (2026-09-22, controller): the live-publication section now notes LiveRelayPush is the same class the GCP lane uses, so a retry that dies before its first step gets the same boundary object; re-read against live_relay.py, unchanged on the AWS side; ge-core live/relay suite green. Earlier: 456 controller rework (2026-09-21): the key denylist became an allowlist from a census of the bundle store, the short volume split respects variable braces, platform log-path variables are permitted as whole sources and a shipped .env is refused; re-read against compose_networks.py and checked against all 66 stored Compose files (0 verdicts changed). Earlier: Ticket 456: compose_networks.py now refuses privileged/cap_add/security_opt/devices/userns_mode, pid/ipc set to host or a container:/service: reference, and any bind mount whose source is absolute, the Docker socket, a home-dir reference, an unresolved non-CONTEXT_DIR ${VAR}, or a path resolving outside the Compose file's directory, with no per-dataset exception; runs at the same admission (task_resources) and runtime (SourceDockerEnvironment.start) boundaries as the existing network checks; re-read against compose_networks.py, aws_batch/resources.py and source_environment.py; test_compose_host_control.py (new, fixtures from the real apex-swe converted bundle) and test_compose_network_isolation.py 125 passed together (-k compose), ruff and mypy clean on packages/ge-core. Already-admitted apex-swe bundles carrying the LocalStack sidecar's docker.sock mount are refused starting their next trial submission; no migration touches the stored bundle. Earlier: 445 pre-push review, OKF 14: batch_scratch.py, which the live publication section cites and both lanes import, is now a declared source as it already was in two-vm-gcp-batch.md. Earlier: ticket 445 D6: _materialise now extracts the ingest slice with a manifest receipt through the shared extract_phase_tree; re-read against aws_batch_runner.py and the rewritten test, which now ships a real tree. Earlier: ticket 445 second half: the live publication section now states that the API reads the agent region store through LiveRelayReader, that AwsBatchRunner.live_relay and the stash are deleted, and that _materialise stages, renames and is followed by discard_output; re-read against aws_batch_runner.py and test_aws_materialise_replaces_whatever_the_phase_tree_held. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 426 / PR 424 (rebased onto #418, 2026-09-17T11:35:55Z): runner contract is the manifest schema plus the Harbor pin; the snapshot probes its own contract before a build; ge-core runner/contract/provenance suites 264 passed; then as before: PR 418 r4 (2026-09-17T02:55:00Z): live_relay.py, live/vm.py and aws_batch/objects.py declared as sources; one relay pull is budgeted across trials and the worker settles the pull before status and cancel; relay, AWS lifecycle and worker durability suites green, repo-wide mypy clean; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: 414 layer 1 (PR 416): PhaseObjects.names(prefix) on the Protocol; the shared run_phase publishes scrubbed live relay objects under the agent phase prefix (test_gcp_batch_runner_live 2 passed, test_named_object_store_names 3 passed); AWS lane behaviour otherwise unchanged; then as before: attested 2026-09-15: factory wires the identity credentials file into the gateway clients; AWS lane behaviour unchanged; then as before: strict_tree_digest gains an optional stat-first byte bound and streams file hashes (PR 397 security review); batch evidence semantics unchanged; then as before: runner build stages workspace-member wheels and exports requirements with --no-emit-workspace; test_build_batch_runner_image_script 13 passed, real --no-push build on beast reaches the pip step past the former failure; then as before: PR357 shared-factory review: Cloud Run identity-token wiring is confined to the configured LiteLLM client; AWS runner construction is unchanged. Focused factory tests pass; no deployment or live acceptance claimed. Concurrent registry-puller evidence: ambient credential resolved once per process, no derived quota project; one pull token per lane reused until 22 min before expiry. Prior evidence: PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: AWS schema-isolation boundary verified with 113 focused tests, including 12 failing-before isolation cases, API lifespan/health, readiness and submit refusal before I/O, worker lane exclusion, valid settings and strict direct models; Ruff and targeted source mypy passed. Malformed JSON source parsing remains outside the boundary. No deployment or live acceptance claimed. Prior evidence: Re-attested after 233c-2b launch-path hook and admission gate; then as before: Re-attested after merging main (PR 290, 307) into 233c-2a; then as before: Final retirement integration with merged PR303/main fac45202: 196 focused source bootstrap/client/token, estate, Compose and AWS admission tests passed; one Docker test deselected. Preserved configured GCP credential origin and both execution-role identities; removed ECR grants and regional maps while retaining approved central source digests. Prior exact retirement head 9ca0d063 passed 6311 Python tests and 1381 web tests, two mocked Terraform cases, both module validations and targeted mypy. Regenerated OKF from repository sources. No live cloud run, IAM deployment or ECR deletion."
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
  - "services/api/tests/test_aws_configuration_admission.py"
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

## Configuration failure boundary

After settings sources decode and merge, shared `Settings` quarantines an AWS
schema error as an unavailable provider with a private invalid marker. This
includes rejected legacy `images` maps even when AWS is disabled. Readiness uses
a fixed diagnostic without rejected values; no AWS runner is registered, the
worker does not serve AWS jobs, and admission/direct runner submission refuse
before cloud or storage work. Other settings and direct AWS models retain strict
validation, and valid AWS settings retain nested environment override behavior.

Malformed JSON syntax is outside this boundary: source decoding precedes model
validation and can still fail startup. Repair the estate configuration and restart
the process; exporting Terraform outputs does not itself deploy an infrastructure
update. The implementation ledger records focused code verification separately
from deployment and live acceptance.

## Acquisition and execution

The API freezes task-derived CPU, memory and disk requirements. An AWS run group
creates one physical job for each task/target/sample slot, each with one Harbor
target and one attempt; the group read model still summarizes children by task
while logical slot lineage identifies every physical execution.

Absent `run.parallelism`, every requested execution is eligible together, and
the lane's slot ceiling (`GE_AWSBATCH__MAX_GROUP_SLOTS`, 128 by default) refuses a
group whose physical executions would exceed it before any job exists. A
positive explicit limit creates deliberate waves. AWS dispatch uses its own
per-admission-pass cap (`max_aws_launches_per_tick`, 500 by default), independent SQL sessions with bounded parallel SDK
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

For a split regrade, the grader trial's lock identifies the source agent trial.
Outcome ingestion reads usage and exception state from that source result and
reads typed ATIF model-call evidence from the same source trial directory. The
grader trajectory cannot prove that the agent called a model. Both phase trees
must already satisfy the Batch attestation digest conjunction before either
sidecar is eligible.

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

Terraform core is pinned at exactly 1.16.4 (`required_version`), installed from `mise.lock`; `make` and `mise run` use that binary, never PATH's. `scripts/aws_batch_estate.py` reads the account from STS and threads it into
Terraform and the exported configuration. `global` bootstraps the private,
versioned, encrypted state bucket with local state and migrates it, then applies
the EC2 Fleet service-linked role and the worker identity; `plan`/`apply` manage
one region at a time behind a saved plan whose summary is printed and refused if
it names a quota, support or foreign-region resource; `outputs` exports the
application configuration (disabled) with central registry identity;
`worker-profile` issues the worker's single access key into `~/.aws`. The main VM uses
that same key: the operator copies the `ge-awsbatch-worker` section into the secret
`ge-main-awsbatch-credentials`, `startup.sh` writes it to `/etc/ge/aws/credentials` (uid
65532, mode 0400), and compose mounts it read-only into the worker, which launches, and the
API, which reads retained logs, with `AWS_SHARED_CREDENTIALS_FILE`. The worker mints the
phases' registry pull token from keyless ambient credentials, so `main_vm.tf` makes the VM's
runtime account a token creator on `ge-registry-puller`. `build_batch_runner_image.py
--provider awsbatch` publishes to `aws-batch-runner` by default, never the GCP
`batch-runner` name (2026-09-30). Runtime and
egress images are built on beast and published to the central Artifact Registry. Deployed identifiers, digests, timings and spend are
in the implementation ledger.

Open work: credentialed-agent, cancellation and restart acceptance on this
account; the per-job (rather than per-phase) IAM boundary; further regions only
on explicit request.

The factory's secret store (`file`, or the `kms` vault on a deployed stack) is
not passed to the AWS runner: per-job secrets are AWS Secrets Manager grants, so
moving the vault changes nothing on this lane.

## Central registry transition (232)

The additive credential layer defines phase-role WIF, a repository-reader
service account, and a dedicated ECS execution role for a short-lived registry
secret. The worker refreshes under a shared PostgreSQL advisory lock before
submission and during reconcile. See `docs/implementation/central-image-registry.md`.
The runtime now stages central task and sidecar references with phase-role WIF,
checks the runner schema through OCI, and gives ECS its separate execution-role
registry secret. The final estate layer removes ECR resources/permissions and legacy image-map
configuration/tooling. Deployment removes the old repository only after consumers
drain and fresh-host acceptance succeeds. Live acceptance is pending.

AWS central-registry admission restricts enabled estates to federation-authorized
regions, freezes aliases through the accepted task version's image bindings, and
checks digest liveness for single and grouped submissions. Missing or ambiguous
bindings refuse admission; publish and review a version with an explicit central
digest instead of changing a previously accepted task's image identity.
Admission takes accepted tasks only; benchmark imports land accepted
(principal decision, 2026-09-28), so the imported corpus is admissible when
its bindings are.

## Late registry runtime review corrections (232 follow-up)

The runtime rollout in #301 preserved the original execution role ARN and ECR
permissions for retained legacy revisions, while new central definitions selected
a distinct registry role. Selecting a central runner or clearing desired inputs
alone did not prove that legacy consumers had drained.

This estate retirement layer removes ECR grants from both roles after those
consumers are accounted for. Both role identities remain, with scoped log-stream
writes and registry-token reads; new phase definitions use the central role and
retain earlier revisions. Mocked Terraform transitions check empty bootstrap and
both central phase definitions, including exact permission sets and role identity.
No live IAM update or repository deletion was performed.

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

The same validator closes host-level control with no per-dataset exception (ticket 456), by
permitting rather than forbidding. A top-level key must be `services`, `volumes`, `networks`,
`name`, `version` or an `x-` extension. A service key must be a row of `_SERVICE_KEYS`, which
holds the 18 keys the bundle store's 66 Compose files use plus plain sizing and process keys
(`cpus`, `mem_limit`, `entrypoint`, `user` and the like). So `privileged`, `cap_add`, `devices`,
`pid`, `ipc`, `uts`, `cgroup`, `sysctls`, `runtime`, `volumes_from` and whatever Compose adds
next are refused without being named. `build` may set only `context`, `dockerfile`, `args` and
`target`; `deploy` may only size `cpus`, `memory` and `pids`; a named volume must be declared
with no options, because `driver_opts` can bind a host path. Every path a service names (a bind
source, an `env_file`, a build context, a build `dockerfile`) must resolve inside the Compose
file's own directory.
`${CONTEXT_DIR...}` counts as that directory because Harbor sets it in the process environment;
a whole-source `${HOST_AGENT_LOGS_PATH}`, `${HOST_VERIFIER_LOGS_PATH}` or `${HOST_ARTIFACTS_PATH}`
is the platform's own folder; any other variable is refused. The short volume syntax is split
at the first colon outside `${...}`, since real sources read `${CONTEXT_DIR:-.}/data:/data:ro`.
A `.env` file beside the Compose file is refused, because Compose loads it and it could define
one of those variables. Against the bundle store (2026-09-21) this changes no verdict: 57 of
66 files are admitted before and after, and the other 9 were already refused for custom
networks. Those 9 are the `apex-swe` files, whose LocalStack sidecar also mounts
`/var/run/docker.sock`; it runs `SERVICES=s3` or `SERVICES=dynamodb`, which never start
containers, so the mount is upstream boilerplate. No `apex-swe` trial has ever been ingested.
This runs at the same admission and runtime boundaries as the network checks above. The local
Docker lane builds `LocalHarborRunner` without `source_image_builds`, so it does not run this
validator.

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

### Admission reads the manifest (2026-09-29)

`resolve_aws_sandbox` reads `task.toml` and the compose files `task_resources`
sizes from through `admission_view`, never a whole-bundle copy, and takes no
`bundle_root`.

### Admission test boundaries

Local/GCP launch limits must not constrain AWS admission. The worker test forces
two AWS submissions to overlap while those other-lane limits are one, and checks
resources plus persisted admission. A separate real-SQL test selects one or 500
candidates from 501 pending rows, preserving the AWS batch-size boundary without
repeating 500 full submit/poll/terminalize lifecycles for the same lane contract.
The selector restricts candidates to the admission pass's ready-job snapshot
before ranking and applying its tick limit; a job ready later waits for the next
pass without hiding a snapshot-ready job behind that limit.


## Runner image and per-job code (2026-09-23)

The AWS phase job runs the toolchain image's bootstrap, which installs the
launching worker's ge-core wheels from `s3://<bucket>/inputs` (the prefix the phase
role already reads, so no IAM change) before `ge_core.aws_batch.runner` starts.
`_submit_phase` ships the wheels with `RunnerCode.env` and passes
`GE_CODE_STORE`/`GE_CODE_WHEELS` as `containerOverrides.environment`. `ensure_ready`
reads each enabled region's image labels once per digest and refuses any image
whose toolchain contract differs or that has none; `contract_reasons` gives
readiness the same verdict. The shared `provider_reason` also refuses a readable
OCI Entrypoint unless it exactly matches `expected_entrypoint("awsbatch")`:
`["python", "/opt/ge/runner_bootstrap.py", "ge_core.aws_batch.runner"]`.
The image's Harbor comes from the fork wheels described in
`okf/architectures/harbor-fork-chain.md`, with its manifest at `/opt/ge/harbor-wheels.json`.
Runner preparation now uses the shared Temporal workflow described in
[worker image preparation](../runbooks/worker-loop.md#automatic-runner-image-preparation-2026-10-01).
The worker adopts a verified immutable digest for all enabled regions without
editing settings. Regions must share the configured runner repository for a
single preparation. Fresh preparation probes require uncached digest resolution, readable labels and provider
metadata for each distinct enabled-region image and check the selected digest
without registry caches. Token, registry or metadata faults keep jobs held;
missing images request repair. Ordinary cached readiness tolerates registry
metadata read failures. `_phase_definition` copies the configured agent or grader
job definition with the selected image, preserving its roles, mounts, networking
and timeout. Submission reads the region configuration after preparation, so
the definition and command both use any digest adopted at that phase boundary.
The completed agent result and retired-host proof are saved before the grader
preparation gate. The intended grader phase is also saved before that gate,
without acquiring a host; the returned handle persists the phase in the job
row. A later poll resumes from that proof without depending on expired AWS
job records. A matching active revision is reused after a restart. The worker IAM
policy permits estate-scoped registration and passing the agent, grader and
registry execution roles to ECS tasks; deployment must apply that policy before AWS preparation can launch.

The shared build Dockerfile names every final stage explicitly: `gcpbatch`,
`awsbatch`, and the non-runner `catalogsync` utility, all from one `toolchain`
stage. The build script always passes the requested target. Only `catalogsync`
bakes ge-core and the workspace members it depends on (`GE_CORE_WHEEL`,
`GE_WORKSPACE_WHEELS`); the image's `requirements.txt` is exported with
`--no-emit-workspace`, so no `-e ./packages/...` line reaches pip inside the
build. That editable line broke every rebuild between #357 and 2026-09-14.

## Retained execution logs (PR334)

The job-log API reads AWS retained output through the same configured AWS profile
as the runner. The manifest and log blobs retain their `agent/` or `grader/` CAS
prefix; an unprefixed bucket lookup is not equivalent. Completed phase digests
can be read from the durable handle before terminal metadata projection. Access
remains submitter/admin only. The same `phase_storage` opener backs the trial
artifact locator (ticket 445), which asks `PhaseStorage.materialise_dir` for one
trial's slice through `select`; the wrapper forwards it to the `agent/`-prefixed
store unchanged. The paired GCP factory exposes its existing worker
credential loader for reuse by diagnostic reads instead of falling back to
ambient credentials when an explicit worker credential is configured.

## Live publication objects (414)

`run_phase` is shared with the GCP lane, so an AWS agent phase publishes the
same live relay objects while Harbor runs: `jobs/<job>/agent/live/<trial>/batches/<seq>.jsonl`
(one durable step batch each, sequence never restarting), `<trial>/meta.json` on
change and a 256 KiB `harbor.log.tail`, written through the phase's `PhaseObjects`
with the phase's own credential and listed by its `names(prefix)`. The scrubber
is built from the VM's own secret payload (`ge_core.scrubber.scrub_materials`),
so no credential material reaches the prefix
(`test_agent_phase_pushes_scrubbed_live_batches_before_done`). The grader phase
publishes nothing. `LiveRelayPush` is the same class the GCP lane uses, so a
retry that dies before its first step gets the same boundary object on the
push's first sync (ticket 450); the two-VM GCP Batch note has the mechanism.
The tail is scrubbed on the VM before it is pushed. The VM
never seals a stream, and since ticket 445 no worker mirrors it: the API reads
the agent phase's region store itself (`job_logs.phase_named_store` builds an
`S3NamedObjectStore` with the `agent` prefix, after the same region-and-bucket
estate check as every other bucket read) through `LiveRelayReader`, as on the
GCP lane. `AwsBatchRunner.live_relay` and the stash around `_materialise` are
deleted; `_materialise` extracts the ingest slice with its manifest receipt
(`batch_scratch.extract_phase_tree`, the same rule and attestation as the GCP
lane), staged beside its target and renamed in, replacing whatever an older
build left there
(`test_aws_materialise_replaces_whatever_the_phase_tree_held`), and
`discard_output` removes the trees once the worker has acked the terminal state.
Cost: one small object per step batch per trial, removed with the job's scratch
prefix.

## Deployment lane allowlist (2026-09-25)

`RunnerSettings.allowed_lanes` (`GE_RUNNER__ALLOWED_LANES`, unset means every lane) names the lanes a deployment launches trials on; the hosted VM sets `["gcpbatch","awsbatch"]` since 2026-09-30 (it runs no trial itself, and docker stays off). The value is the `prod-only` row in `packages/ge-core/src/ge_core/deployment_switches.py`, beside the `required` `GE_AWSBATCH` row; `infra/main-vm/env.example` is tested against both. `RunnerSettings.lane_refusal` returns the reason every refusal uses. `POST /jobs` refuses after `resolve_sandbox` picks the lane. `POST /run-groups` refuses before any lane probe. `lane_readiness` reports the lane not ready with the same reason, so the launch form shows it.

The estate CLI derives runner registration repositories from the saved regional
configuration and an explicit `global --runner-image` input. Global IAM permits
only immutable images in those repositories and refuses explicitly privileged
containers; an omitted privilege flag retains AWS's default `false`. An empty
estate gets no registration grant. Updating a digest in an authorized repository
needs no further IAM change. This policy has local mock-provider coverage; AWS
live validation remains excluded.
Fresh estate setup supplies the planned runner image to the initial `global --runner-image` command before regional configuration exists.


## Runner contract foundation (2026-10-02)

The recipe ingredient covers executable runner inputs, including provider entrypoints and parser directives, while ignoring catalog-only edits and ordinary comments. The worker and image contract formulas include this ingredient when automatic preparation is enabled. A legacy runner is replaced through the publication workflow rather than a manual rebuild. Hosted workers read the baked descriptor and reject an invalid or missing contract.

Prepared job definitions are selected from the paged ACTIVE revisions on each launch, so deregistration cannot leave a process using a stale cached ARN. An uncertain grader fleet acquisition remains nonterminal until reconciliation releases its journal; that proof makes the next allocation read refused.
