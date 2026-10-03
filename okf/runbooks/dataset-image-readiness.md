---
type: runbook
title: "Runbook: Dataset Image Readiness and Pre-Publish"
description: "How to verify a dataset's container images are live in the registry, publish them, and how the submit-time gate handles a run whose images are missing: refused for a non-admin or any other reason, held PENDING on the publish it starts for an admin (422)."
resource: "services/api/src/ge_api/services/dataset_images.py"
tags:
  - runbook
  - gcp-batch
  - dataset-images
  - registry
  - pre-publish
  - verification
timestamp: "2026-10-03T01:26:28Z"
status: stable
covers:
  - "infra/control-plane/dev/protected_evidence.tf"
sources:
  - "services/api/src/ge_api/services/cli_evidence_storage.py"
  - "services/api/src/ge_api/settings.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/cli.py"
  - "packages/ge-core/src/ge_core/harbor/source_approval.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/harbor/image_sources.py"
  - "packages/ge-core/src/ge_core/harbor/source_environment.py"
  - ".notes/tickets/functional/179-per-dataset-image-prepublish.md"
verified:
  by: "claude/local-docker-public-digests"
  at: "2026-10-03T01:26:28Z"
  method: "Local Docker public digests (2026-10-02): extended the 2026-09-28 principal decision paragraph to the local Docker lane; read against sandbox._docker_images_from and local_image_staging. Earlier: EC2 lane layer 2 (2026-10-02): read against sandbox._docker_images_from (lane parameter) and _ec2_sandbox; dataset_images.py untouched. Earlier: Store nothing, layer 2 (SN-U2/U3, 2026-10-02): the image-sources section says the admission view is an in-memory ManifestTree under caps and inspect_image_sources, approved_source_images and image_sources.contained take a TaskPath; read against image_sources.py, source_approval.py and bundle.admission_view."
  details: "Earlier: AWS Batch retired (2026-10-02): read against sandbox.py (no _aws_admission disk check) and the direct runtime's validate_compose_networks; dataset plan/verify/publish code untouched. Earlier: Codex review body (2026-10-02): read against DatasetImagePublisher.plan (mapping check before registry_ref_for); test_a_live_external_mapping_is_kept_under_a_reserved_name red then green. Earlier: Codex round 5 (2026-10-02): read against images.cleaned_repository; test_the_managed_repository_is_reserved_wherever_the_runner_image_lives red then green. Earlier: Codex round 4 (2026-10-02): read against images.cleaned_repository and refuse_cleaned_package, dataset_images.registry_ref_for; test_another_projects_ge_repository_is_not_the_cleaned_one red then green. Earlier: Codex round 3 (2026-10-02): read against images.refuse_cleaned_package and record_image, ingest.ImageCache.intern (calls record_image), dataset_images.record_registry_image (converts to registry_path_reserved); test_ingestion_cannot_record_an_image_under_a_cleaned_package and test_an_external_registry_image_with_a_runner_like_name_is_recorded red then green. Earlier: Codex round 2 (2026-10-02): read against dataset_images.refuse_reserved_path, registry_ref_for and record_registry_image, and scripts/push_task_image.py (calls record_registry_image); test_recording_a_task_image_under_a_cleaned_package_is_refused red then green. Earlier: Runner image cleanup (2026-10-02): read against dataset_images.registry_ref_for and RUNNER_PACKAGES and infra/gcpbatch/main.tf runner_packages; test_a_task_image_named_like_a_cleaned_runner_package_is_refused red then green; test_dataset_images.py 68 passed. Earlier: In-process Cloud SQL (2026-09-30): settings.py gained two Cloud SQL connection fields; no image-readiness setting changed. Earlier: Attestation only (parity lane C, 2026-09-30): cli.py passes cli_home_root to its catalog service; re-read the readiness commands this runbook cites, unchanged. Earlier: Temp leaks (2026-09-29): harbor_dataset_import records the snapshot root from the worker thread so a cancel during mkdtemp still removes it, and removes it even when closing root_fd fails; _create_snapshot_root removes the dir if chmod fails. Re-read against import_harbor_dataset's finally; test_cancellation_while_the_snapshot_root_is_created_leaves_nothing red then green. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: No local task data (2026-09-29): image inventory and the worker remap read admission_view, source builds add compose-named Dockerfiles by exact path; re-read against dataset_images.py, image_sources.py declared_build_files and ge_core/bundle.py; test_dataset_images.py, test_on_demand_images.py and test_image_sources.py green. Earlier: Benchmark imports accepted (2026-09-28): benchmark_reference imports now land accepted (TaskProvenance.imported_state), so org source readiness counts imported on_demand versions; recorded the principal's Docker Hub exemption for Batch-VM source builds; re-read against dataset_images._stored_image_inventory, bundles.index_prepared_bundle and image_build.BUILDKIT_IMAGE. Earlier: Main VM layer 2 (2026-09-28): GE_API_IMAGE_LIVENESS_VIA_DATASET_QUEUE (default off) runs the submit-time probe as ImageLivenessWorkflow on the dataset queue, whose image_liveness activity uses the build host's docker; the probe keeps its slots, 30 s budget and fail-open. Read against dataset_images.image_liveness_from_settings/_fail_open, temporal_control.probe_liveness and image_activities.liveness; test_dataset_images (two new tests red then green) and test_catalog_sync_and_liveness green. Earlier: Invite friends (2026-09-25): re-read the dataset-images commands and liveness section against cli.py's and settings.py's diffs. Earlier: PR 485 round 2 (2026-09-23): record_image inserts with ON CONFLICT DO NOTHING and re-reads, so two writers seeing no row share it instead of the second failing on the unique key; re-read against services/images.py. Earlier: PR 485 round 2 (2026-09-23): the origin rule is stated per caller (only reject_other_origin callers are refused); re-read against record_image. Earlier: Controlled taxonomy (2026-09-22): cli.py gained a sibling controlled-taxonomy backfill command and settings.py gained its excluded classifier secret; dataset image plan, publish, verify, hold, and recovery behavior is unchanged. Re-read the CLI and settings diff against this runbook. ticket 472 (2026-09-22): the ceiling is checked after the poll, not first, and fails only a publish still in flight; 48 quota-queued automationbench jobs would otherwise have failed as image_publish_timeout 45 minutes after a publish that took four seconds. Re-read against service.py `_recheck_image_publish` and jobs.py `pending_publish_hold`. Earlier: PR 453 review round 2 (2026-09-21): this entry replaces one that described the first version (innermost cause, `_root_cause`, `_NON_RETRYABLE`). As committed: a held job shows the first `ApplicationError` under Temporal's wrappers (`temporal_control._classified_cause`), scrubbed and cut to 1000 characters by the worker; it waits only for a cause in `dataset_images.CONNECTIVITY_ERRORS` the activity did not mark non-retryable; before restarting it asks for the workflow id's latest run and launches from one that already succeeded (`_newer_publish_succeeded`). Re-read against temporal_control.poll_images/_classified_cause, ge_worker service._recheck_image_publish/_newer_publish_succeeded/_restart_image_publish, jobs.pending_publish_hold and dataset_images.CONNECTIVITY_ERRORS; worker job-submission suite 107 passed. Earlier: ticket 451 (2026-09-20): services/api/src/ge_api/cli.py gained the verifier-details-backfill subcommand and imports; re-reviewed, no dataset image readiness command or step changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; then as before: 422 (PR pending): a submission whose only refusal is local-only images is held PENDING on the publish it started (pending_image_publish_* columns, migration 2a95a45b90ec); the worker polls the workflow per claim, remaps and launches in the same claim, fails on workflow failure or after 45 minutes; api sandbox/jobs/dataset-images suites 106 passed, worker job-submission and barrier suites 94 passed, HTTP-level hold tests for /jobs and /run-groups added; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation: PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP registry refresh evidence: 46 focused tests and one real Docker hostile token-realm fixture passed; no cloud acceptance claimed. GE-265A prior evidence: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. PR297 inactive-source regression: 99 focused CLI, readiness and source admission tests passed; inactive source aliases cannot suppress portfolio shared dependencies, and indexed inactive bundles are not materialized. PR297 CLI follow-through: 97 focused CLI, readiness and source admission tests passed; plan and verify share one inventory and exact-digest probes. PR297 compatibility follow-through: 17 focused protocol and phase-transition tests passed; scoped source readiness regression tests passed. PR297 review follow-through: 109 focused API tests and 141 core tests including four real Docker approval/denial/stage-identity/tag-repoint probes passed. GE-265B: 101 focused core tests, 54 API admission tests, 30 runner/manifest tests passed; real Docker approved-base, inherited-ONBUILD denial and local-registry tag-repoint proofs passed. No cloud deployment or network-isolation acceptance claimed. Previous evidence: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming main evidence: 232 follow-up reconciled with main 744608c4, preserving source protocol 3 and private token-channel contracts. 92 focused admission, Compose, source-build and token-channel tests passed with 11 Docker tests deselected; three mocked Terraform transitions passed. Verified retained execution-role permissions, distinct central role selection, exact pinned-reference inspection sizes and digest-matched alias fallback. Task schema/API/generated-job-config inspection disproves task.toml extra_docker_compose propagation; direct Harbor overlays retain runtime validation. No deployment or live cloud acceptance performed."
  status: pass
stale_after: "2027-09-05"
related:
  - "okf/runbooks/benchmark-onboarding.md"
  - "okf/architectures/two-vm-gcp-batch.md"
---

# Runbook: Dataset Image Readiness and Pre-Publish

## Why this exists

For shared-image tasks, a Batch VM runs a task by pulling that task's container images (`<ds>-env`,
`<ds>-grader`, any prebuilt/verifier image) from Artifact Registry by digest.
If an image is not published, the run cannot pull it. Before 179 the submit-time
pre-flight trusted an `environment_images` **database row**, not the live
registry, so a **stale row** (the row exists but its digest was deleted or
garbage-collected) passed the check and the trial died mid-run as
`environment_image_unavailable`. That was the second half of the hil-bench
zero-success batch.

## The readiness model

A shared-image reference is **ready** only when its image is **live in the registry right
now** -- exactly the state `ge-ingest dataset-images plan` calls `mapped`. A
database row alone is not readiness. "Ready to run any dataset, anytime" means
every shared-image reference is `mapped`; opted-in source outputs use
`build_on_run` as described below.

Every `environment_images` row is written by one function, `record_image` in
`services/images.py` (484): ingest, the contract recorder and the publish path all
call it. It inserts on first sight of `(reference, digest)` with an insert that yields to a
concurrent writer on the unique key and reads back the row that won, and on a match a verified
registry resolution promotes the row (sets `registry_host`, the registry repository
and `digest_source=registry_digest`), replacing a host that was only parsed from the
name; a publish replaces the coordinates outright. Blanks are filled, nothing is
demoted, and `image_origin` never changes. Ingest and publish reuse an existing row
whatever origin they name; only a caller that asks (`reject_other_origin`, the
contract recorder) is refused, before any write, when its origin differs. The case that forced this: on a containerd image store ingest resolves a
local build to the very manifest digest the push later reports, so the publish landed on
the local-only row and, before 484, only re-dated it; `registry_image_map` then kept
refusing an image the registry had.

## Commands

Run these from a checkout with the catalog + registry reachable (the same
environment the build host uses). `<ds>` is the task org, e.g. `apex-accounting`.

- **verify** -- read-only readiness. Prints one `<ds>\t<image>\t<state>` row per
  image (`ready`, or the action that would publish it: `record`/`push`/`build`,
  or an error code such as `image_unbuildable`). **Exits non-zero if any required registry image
  is not ready or a source bundle is invalid**, so CI or a launcher can gate on it:

  ```sh
  uv run ge-ingest dataset-images verify <ds>
  ```

- **plan** -- the same per-image survey, diagnostic only: a not-ready image does
  not by itself fail the command (unlike `verify`). It still exits non-zero if a
  dataset raises an error -- an invalid portfolio, an unbuildable image, or a
  registry/database failure -- so scripts should not assume exit 0. `--all`
  surveys every org that has tasks.

- **publish --wait** -- publish every not-yet-live image, **block until the
  publish workflow finishes, then verify**. Exits non-zero if the dataset is
  still not fully ready afterward. Without `--wait` it stays fire-and-forget
  (starts the workflow, prints its id, returns immediately):

  ```sh
  uv run ge-ingest dataset-images publish <ds> --wait
  ```

Publishing reuses an existing live mapping or registry tag, or pushes an
already-present local image; it runs a dataset's `build.sh` on the build host
**only when the image is absent locally**. So after changing `build.sh`, rebuild
the image locally first (or remove the stale local image) before publishing, or
the registry keeps the old build. Publishing stays an explicit operator action
(auto-publish is off; ticket 175 owns that security decision). A task image whose
path in this estate's own repository (`GE_GCPBATCH__REGISTRY_HOST`/`GE_GCPBATCH__PROJECT`/`ge`,
`images.cleaned_repository`) starts with a cleaned package (`batch-runner`, from
`ge_core/registry_cleanup.json`) is refused by `images.record_image`, the writer that
`dataset-images publish`, `scripts/push_task_image.py` and corpus ingestion all reach
(publish and the push script report it as `registry_path_reserved`), because that
repository's cleanup policy deletes those packages' untagged builds by age. An image in
another registry or project, such as `ghcr.io/acme/batch-runner-env` or another project's
`ge/batch-runner-env`, is recorded as usual, and `plan()` keeps a live mapping like that
before it names a local target, so the reservation binds only when one is published.

## The submit-time gate

When `GE_API_IMAGE_LIVENESS_CHECK` is on, every job and run-group submission
verifies that each mapped image is still live in the registry. A dead or missing
image is refused **at submit**, before any VM, with:

> image '<ref>' is local-only with no pushed registry digest ...
> run `ge-ingest dataset-images publish <ds>`

The check is **fail-open**: if the registry is unreachable from the API host it
never refuses a valid submission (the mid-trial classifier remains the backstop),
which is why the flag ships **off by default** -- turn it on only once the API
host can reach the registry. A host with neither docker nor ssh to the build host
(the main VM) also sets `GE_API_IMAGE_LIVENESS_VIA_DATASET_QUEUE`: the probe then
runs as `ImageLivenessWorkflow` on the dataset queue, on the orchestrator's host, and
a queue with no worker fails open like an unreachable registry. The liveness check is not admin-gated: a stale
image is caught for every submitter. What differs by role is what happens next:
a non-admin is refused at submit; an admin's job is held on the publish (below).

Since 422 an admin submission whose *only* refusal is local-only images is not
refused when the publish workflow starts: the job (or that task's children in a
run group) is created `PENDING` with `wait_reason = 'image_publish'` and
`last_error = "waiting for image publish <workflow id>"`. Its job workflow waits in
the prepare step, reading the latest run of `images_workflow_id(<org>)` (the task's or the draft's, `jobs.publish_org`)
(`poll_images`, one RPC), remaps the bundle's images from `environment_images` once
it completes and then waits for capacity. It fails the job with the resubmit text
after `IMAGE_PUBLISH_WAIT_CEILING` (45 minutes from submit) only while the publish is
still running or being restarted (472): a job queued behind quota past it launches
once its publish has completed.
Non-admins and any other refusal reason still get the submit-time refusal above.

A failed workflow is read to the activity's own error (ticket 458). Temporal wraps
it under "Activity task failed", and until 458 that wrapper was the whole error a job
showed. Below the activity's `ApplicationError` sits a second, synthetic one (type
`ImagePublishError`, never non-retryable), because the activity raises with
`from exc`; `_classified_cause` therefore takes the first `ApplicationError`, not
the innermost. `poll_images` reports its type and message
(`build_host_unreachable: ssh beast: ...`). A held job waits only for a cause in
`CONNECTIVITY_ERRORS` (`dataset_images.py`, the registry the readiness sweep
already aborts on: build host or registry unreachable, a command that timed out or
could not start) that the activity did not mark non-retryable:
`_restart_image_publish` starts the workflow again, holds the job on the new run id
and defers it. Many held jobs share one failed run id, so the worker first asks for the
workflow id's latest run (`_newer_publish_succeeded`): when another job's restart has
already finished, this job launches from it and starts nothing. The 45-minute ceiling
is checked after the poll and a restart never extends it. The cause is scrubbed
(`ge_core.scrubber.scrub`) and cut to 1000 characters before it reaches `last_error`,
which `/runs` shows publicly: a build failure carries 15 lines of `build.sh` output. Every other cause, a bad `portfolio.toml` included, still fails the job at once,
now with the real cause. On 2026-09-21 a build host that was offline failed all 50
jobs of run group `8f46380b` in two minutes.

A replacement job inherits its source's hold, run id included (`pending_publish_hold`).
That run is the one that failed, so before 458 an operator retry of a publish failure
could never succeed. The replacement now restarts the publish by the same rule.

### Reading a task's image sources (2026-09-29)

`_stored_image_inventory` and the worker's post-publish remap read a task's
admission files through its manifest (`admission_view`) rather than copying the
bundle; an indexed task with `runtime_image_references` and no `on_demand`
policy is still answered from the row. For a source build the view also holds
the Dockerfiles its compose names (`declared_build_files`), matched by exact
path so a compose value is never treated as a glob. Since SN-U2/U3 (2026-10-01) that
view is a `ManifestTree` held in memory under per-file caps, never a temporary
directory, so `inspect_image_sources`, `approved_source_images` and the role-directory
containment check (`image_sources.contained`) take a `TaskPath` and answer the same
for a stored task as for a tree on disk.

## Tire-kick / functional test plan

1. `verify apex-accounting` -> every image `ready`, exit 0.
2. `verify <a-not-fully-published-ds>` -> `record`/`push`/`build` rows naming
   what is missing, exit non-zero.
3. `publish <ds> --wait` on (2)'s dataset -> completes, then `verify` is clean.
4. Launch real batches on a ready dataset -> zero `environment_image_unavailable`.
5. Gate (needs the API deployed with the flag on): submit against a dataset with a
   stale row as a non-admin -> early refusal that names the publish command, not
   a mid-trial death; as an admin -> a `PENDING` job whose `last_error` names
   the publish workflow, which launches once the publish completes.

## Per-task source builds (GE-265)

A bundle explicitly opts in with `[metadata.ge] image_policy = "on_demand"`.
For these tasks, readiness validates packaged recipes and reports `build_on_run`
in `plan` and `verify`; a successful source check does not prove the Dockerfile will
build. Publishing excludes source outputs. Image-only services retain registry
requirements through immutable task approvals, as do external Dockerfile bases.
When registry liveness is available, a missing approved digest refuses admission;
there is no mutable-tag fallback.
The readiness sweep inspects each bundle once and retains discovered source builds
even when its runtime index has not yet been populated. Build failures remain
per-task errors.

Principal decision (2026-09-28): Batch-VM source builds may pull their approved
`docker.io` digests, both task bases and the pinned `moby/buildkit` builder, from
Docker Hub; these are not mirrored into Artifact Registry.
Principal decision (2026-10-02): the local Docker lane takes the same approved
public digests as they are, pulling each by digest and checking its RepoDigest
before Harbor starts. The ec2 lane still takes only central-registry pins and
says so when it refuses one.

Package self-contained `environment/` and `tests/` contexts, regenerate admission
evidence, then import Terminal Bench 2 verified before Terminal Bench 4. Apply the
task-policy migration and deploy compatible cloud runner images before a scored
cloud smoke run. See `docs/implementation/per-task-image-builds.md` for the supported
Compose subset, dependency handling, cleanup, and remaining live acceptance.

## Compose networks after image readiness (232 follow-up)

Registry readiness does not change dataset `plan`, `verify`, `publish`, or digest
liveness behavior. A ready image can still belong to a task whose Compose network
configuration refuses direct Harbor startup. Reauthor network overrides as default
managed bridges before submitting that task version. (The AWS host-capacity check
this section once described left with the AWS Batch lane on 2026-10-02.)

## Immutable source dependencies (GE-265B)

Readiness refuses missing or malformed task-owned image approvals, and probes
each unique approved digest directly. Missing or mismatched digests are reported
against the task archive and source alias; local recipes keep `build_on_run`.
This uses the same single bundle inventory as shared-image discovery and never
looks up a newer global catalog alias to approve a source base. Source-policy
alias conversion permits inherited references only when that literal alias is
already approved in the task's parsed closure; internal stage names stay local.
Group admission checks immutable source approval before legacy metadata fallback;
source tasks fail closed if runtime indexing still fails. Runtime backfill
refreshes discovery only; legacy tasks need a new imported or reviewed version.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

Org-level source readiness checks accepted versions that are current or pinned by a canonical dataset publication; benchmark imports land accepted, so every imported on_demand version counts. It excludes unaccepted source drafts and superseded unpinned source versions, while preserving pinned historical versions as blockers when their approval is missing. Shared-image discovery keeps its existing inventory scope. Only included source versions contribute aliases that exclude task-local recipes and source dependencies from portfolio publication; inactive versions cannot hide portfolio shared-image requirements.

`plan` and `verify` share a single inventory and approved-digest probe path.
A missing source dependency appears as `unavailable` with its exact target in
`plan`; diagnostic planning still exits zero for missing images while `verify`
exits nonzero. Planning retains shared-image `--force` and unplannable-image
error behavior. The publication workflow receives only publishable shared
references, so it never pushes task-local recipes or approved source inputs.

## Isolated source-build networking (GE-265A)

Add [metadata.ge.build_network] with mode="allowlist" and exact lowercase allowed_hosts for registry/auth/CDN and package destinations, or mode="none" for builds requiring no fetches. Missing/invalid build permissions fail readiness and cloud admission. Immutable source_images approval remains independently required; do not derive build hosts from runtime allowlists. See [source build networking](../../docs/source-build-network.md).

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or the local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. Local authentication behavior remains unchanged.

Exact digest-pinned ancillary images are sized without mutable task bindings.
Exact-reference inspection evidence is retained across registry-copy RepoDigest
differences; repository/alias fallback requires matching the pulled digest.
Duplicate content sizes use the maximum once, and unrelated mutable aliases remain
restricted to the accepted task's bindings.

## Retained evidence repair does not certify image readiness

The shared `ge-ingest cli-runs` command can attach exact completed evidence to an
existing canonical publication with `--existing-publication-evidence`, explicit
`--publication-id`, and exact `--run-id`. This mode does not publish or rebuild
images, re-admit mutable Task source, or promote catalog readiness. Canonical
Task membership and source/analyzer provenance still fail closed before CAS
writes; normal image plan/verify, source-build approval, submission, and
unscoped maintenance gates remain unchanged.

All imports default to `full`, including existing-publication evidence. An
administrator can explicitly select the legacy numeric policy, which retains
complete originals and creates a numeric derivative for indexed results.
Authorized artifact routes recover available originals, including analysis
traces and reference text; missing or unavailable originals leave the derivative
readable. Existing policy or digest drift is refused before upload. Neither
policy proves image readiness or that a new trial can execute.


## Retained evidence storage

Numeric repair imports use existing storage by default. The optional
`GE_API_PROTECTED_EVIDENCE_STORAGE__*` override does not require a new bucket.
Check task configuration and resolved sandbox mounts/injected credentials when
assessing agent access; worker-level bucket permissions are not sufficient proof.

## Native source recipe options

Explicit `on_demand` tasks may retain a leading Dockerfile `# syntax=` directive. Its exact frontend reference is a separate required `metadata.ge.source_images` key alongside FROM/COPY dependencies; approve a fully qualified immutable digest. The task builder passes the approved digest (or a digest-preserving mirror) as `BUILDKIT_SYNTAX` without rewriting the recipe. Missing/mutable approvals and caller-supplied `BUILDKIT_SYNTAX` remain refused. A directive inside a heredoc or after an ordinary comment is not a frontend declaration.

Compose `build.no_cache` accepts a boolean and is forwarded per recipe as BuildKit `--no-cache`; omission or `false` retains caching. These options do not infer source mode, change prebuilt tasks, or establish full build-network/download closure.

## Native Compose build-context compatibility

Source inspection resolves only Harbor's known `${CONTEXT_DIR}` placeholder in
Compose build contexts to the resolved task role directory. The existing bundle
containment guards still reject parent traversal and escaping symlinks; arbitrary
host environment variables are not interpolated. Relative task roots and the
prebuilt policy path retain their behavior. Native Compose files remain unchanged.

Validation: 165 focused image-source/build/recovery tests passed, with 10 Docker
fixtures deselected. Both exact Terminal-Bench-Science 0.1 native sidecar contexts
(inverse-lithography and noisy-blackbox-optimization) pass static inspection through
a pure source-policy selection hook with unchanged task/Compose hashes. This is
parser compatibility evidence, not a completed image build or cloud acceptance.

The dataset importer's `ge-harbor-import-*` snapshot root is removed on every exit, including a cancel that lands while the worker thread is still creating it (the thread records the path before the await returns) and a failure closing the manifest root. A stateless task image builder's `ge-task-build-*` temp root is removed when the builder is released, as the worker-loop runbook describes.
