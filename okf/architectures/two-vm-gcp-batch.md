---
type: architecture
title: "Two-VM GCP Batch Execution Architecture"
description: "Isolated two-phase evaluation architecture on GCP Batch running agent interaction and rubric verification across distinct virtual machines."
resource: "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
tags:
  - architecture
  - gcp-batch
  - execution-topology
  - sandbox
  - isolation
  - regrade
timestamp: "2026-12-23"
status: stable
sources:
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "services/api/src/ge_api/services/sandbox.py"
  - resource: "services/api/src/ge_api/services/task_runtime_backfill.py"
  - resource: "packages/ge-core/src/ge_core/live_relay.py"
  - resource: "packages/ge-core/src/ge_core/live/vm.py"
  - resource: "packages/ge-core/src/ge_core/live/watcher.py"
  - resource: "packages/ge-core/src/ge_core/live/publisher.py"
  - resource: "packages/ge-core/src/ge_core/live/native_tail.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/file_scrub.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/scrubber.py"
  - resource: "packages/ge-core/tests/test_live_team_redaction.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/objects.py"
  - resource: "packages/ge-core/src/ge_core/ports/runner.py"
  - resource: "packages/ge-core/tests/test_gcp_batch_team_wire.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/operator_exec.py"
  - resource: "packages/ge-core/tests/test_gcp_batch_operator_exec.py"
  - resource: "services/api/src/ge_api/services/runner_handles.py"
  - resource: "services/api/src/ge_api/services/run_purge.py"
verified:
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:34:30Z"
    details: "Attestation only (task storage unreachable, 2026-10-12): the gcpbatch admission now answers 503 when the store cannot be reached; run-submission.md states it, and this note's Submit reads admission files only section still holds."
    method: "Read the Submit reads admission files only section against resolve_run_group_sandboxes and _group_facts; it says nothing about outages."
  - by: "claude/batch-gpus-per-task"
    at: "2026-10-12T03:53:57Z"
    details: "GPU and CPU in one group (2026-10-12): the GPU tasks section says gpus is a per-task kwarg on the gcpbatch lane row, so a run group launches GPU and CPU tasks together."
    method: "Read that sentence against run_group_lanes.EXECUTION_LANES (gcpbatch per_task_kwargs), routers/run_groups._resolve_sandboxes (the shared-plan comparison) and sandbox._task_gpus; test_a_launch_mixes_gpu_and_cpu_gcpbatch_tasks red (409) then green. The rest of the note was not re-read."
    status: pass
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:50:47Z"
    details: "Tasks Harbor cannot regrade ([[steps]] or a shared verifier) run as one phase graded in place instead of being refused; Phase 1's credential sentence names the exception. The rest of the note was not re-read."
    method: "Read the new section against sandbox.resolve_sandbox and resolve_run_group_sandboxes, regrade.regrade_reasons, JobSubmission.environment_kwargs and sandbox_columns, and GcpBatchRunner.submit, the agent-done branch, phase_tree and _output_dir, and batch_evidence (batch_job_dir, _job_reason, _graded_in_place_reason, inspect_batch_runs); test_a_task_harbor_cannot_regrade_runs_and_grades_in_one_phase, test_gcpbatch_graded_in_place.py and test_a_job_graded_in_place_ingests_its_agent_tree_as_attested fail on the prior source."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T01:30:00Z"
    details: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): batch_evidence.strict_tree_digest gains an opt-in internal_symlinks flag; the Batch regrade reads a CAS tree and never sets it; nothing this note describes changed."
    method: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route, no longer served and CATALOG_FRESH; no claim rests on the changed code. Not re-read otherwise."
    status: pass
  - by: codex/skill2env-hosted-acceptance
    at: "2026-10-10T15:46:52.719966+00:00"
    method: "Scoped credential transport: read the added paragraph against _job_request, _load_secret_from_env and read_secret_version. Agent, grader and regrade use the common request builder. The legacy payload reader remains for rollout compatibility. Review correction: read invariant 5 against the three output-prefix grants and test_run_bucket_access.py; corrected its outdated jobs-only statement. No other security assertion is re-verified."
    status: pass
  - by: "claude/judge-error-messages"
    at: "2026-10-09T20:17:20Z"
    method: "Pin move 056edc7f (2026-10-09): read that sentence against packages/ge-core/pyproject.toml's pin; 056edc7f descends from 66d96fd4 on the GE pin line, so the GPU support stays. The rest of the note was not re-read. Earlier: Skill overlays (2026-10-08): read that paragraph against run_phase and resolve_job_config in gcp_batch/runner.py and the agent-manifest construction in adapters/gcp_batch_runner.py; test_gcp_batch_runner_script.py's two overlay tests and test_gcp_batch_runner.py's manifest test pass. The rest of the note was not re-read. Earlier: Regrade button (2026-10-07): read that sentence against _create_run_group_attempt_replacement and _build_frozen_grading_replacement and test_regrade_of_a_run_that_kept_only_its_output_ref_builds_the_cas_regrade; the rest of the note was not re-read. Earlier: Run-group retry panel (2026-10-07): read that sentence against _create_run_group_attempt_replacement (grader_regrade is false for an operator request); the rest of the note was not re-read. Earlier: Pin sentence only (Harbor pin 66d96fd4, 2026-10-07): the GPU paragraph named b7a9016d as the pinned fork; 66d96fd4 adds harbor-patches#26, which touches only installed-agent adapters and their base, so only the commit named in that sentence changed; the rest of the body was not re-read. Earlier: Aikido YAML finding (2026-10-05): read only the SafeLoader sentence against _ComposeLoader and its constructors; three Python constructor probes are rejected on both baseline and current source, and 323 scoped Compose checks pass. Loader behavior is unchanged; no cloud or whole-note verification is attested. Earlier: Pin sentence only (Harbor pin b7a9016d, 2026-10-06): the GPU paragraph named 2b214569 as the pinned fork; b7a9016d contains #637 unchanged (harbor-patches#24 and #25 touch only the antigravity agent, agents/base.py and their tests), so only the commit named in that sentence changed. Earlier: Handle row only (2026-10-05): read against GcpBatchRunner.read_typed_handle (row or None); test_a_handle_file_on_the_worker_disk_is_never_read failed before the removal and passes after; a read-only query the same day found no unfinished gcpbatch job. Earlier: EC2 lane retired (2026-10-05): read against infra/main-vm/env.example and the runner.allowed_lanes row in deployment_switches.py (test_the_prod_template_sets_every_prod_switch). Earlier: Skill2Env client sharing (2026-10-05): read only the new client-sharing paragraph against client_channels and _c. The accessor delegates to the existing owner-managed bundle without changing allocation, credential scope or closure. All 31 selected ordinary Batch client-lifetime and recovery checks pass locally. This is not hosted or whole-note verification. Earlier: Optional daily build limits (2026-10-04): read only the added builder-limit passage against RunnerCloudBuildSettings and claim_build_budget. Three regression cases failed before the change; 188 focused admission, executor, activity and Cloud Build checks passed afterward. Default configuration permits a fourth distinct successful build; explicit count-only, runtime-only and combined limits still refuse exhaustion. No new cloud build, trial or whole-note verification is attested. Earlier: Read against GcpBatchRunner._runner_image/inspect_runner_image and runner_images.REPAIRABLE_REASONS. The real isolated registry reproduction accepted an unsigned manifest before this fix; 542 adapter, worker, policy and API checks pass afterward, including provenance refusals, exact-digest recovery and concurrent probes. Whole-note and current-fix cloud execution are not attested. Preserved main CAS attestation: Read against gcp_batch_runner._tree_store, job_logs.phase_storage and gcp_batch/runner.py run_phase; test_a_migrated_estate_reads_legacy_trees_only_from_the_cas and test_a_migrated_estate_opens_legacy_trees_only_in_the_cas red then green. Prod copy verified 2026-10-03: 66,076 objects, names, sizes and crc32c all match. Earlier: Read the final handle paragraph against HANDLE_SCHEMA_VERSION, GcpBatchHandle.upgrade_older_versions and GcpBatchRunner preparation helpers. The parent checkout passes 419 adapter, tree and GPU tests after the schema patch; its cache reproduction had 20 failing cases before the fix. No cloud or whole-note verification is attested. Earlier: Scoped ordinary-advance check (2026-10-03): read only the new ordinary-advance paragraph against GcpBatchRunner._complete_advance, _release, _status and _terminal. The 19 behavioral cases failed before the guard while two unchanged ordinary/quota controls passed; all 21 selected cases and the 343-test adapter file pass afterward. Scoped Ruff and mypy pass. No cloud or whole-note re-verification is attested. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Scoped publisher check (2026-10-03): read the new publisher paragraph against runner_image_workflow.py, runner_build_executor.py, runner_image_activities.py and runner_main.py; managed execution and signing remain separate from later worker adoption. The 450-test focused publisher suite passed; cloud/IAM deployment is not attested. Earlier: Local Docker public digests (2026-10-02): attestation only: resolve_sandbox and resolve_run_group_sandboxes for gcpbatch are unchanged; Batch source builds already pulled approved docker.io digests (dataset-image-readiness, 2026-09-28 decision). Earlier: GPU host setup key pin (Codex security review, PR 641): the GPU section names the pinned key digest; read against client.GPU_HOST_SETUP. Earlier: Read against content_store_sweep.configured_content_stores and job_logs.phase_storage; test_the_batch_bucket_stays_in_the_sweep_after_its_trees_are_migrated, test_a_failed_batch_probe_closes_the_client_it_opened and test_trees_outside_this_estate_close_the_client_they_opened red then green. Earlier: Bridge-safe task Compose (PR 659, 2026-10-03): the shared-runtime section's allowed and refused Compose forms, the egress-sidecar rule, the namespace-join rules, the node, character and type caps and the plain-hostname rule read against compose_networks.py and source_environment.start; a local reproduction of METADATA_GUARD blocked each allowed network form and docker run --add-host with a newline wrote a second /etc/hosts line; test_compose_bridge_networking.py green. Re-read after merging the PR 662 sweep. Round 13: the reserved sidecar name and the merge-key budget read against compose_networks.validate_compose_networks and _ComposeLoader.flatten_mapping. Round 14: the merge budget sentence re-read against _ComposeLoader.flatten_mapping. Earlier: Read against gcp_batch_runner.phase_tree/_tree_store and batch_evidence.load_phase_tree; test_gcp_batch_trees 10 passed, 4 of them failing on main's batch-bucket-only read; ge-core + worker + job_logs + sweep 4675 passed. Earlier: Codex round (2026-10-02): read against GcpBatchRunner._tree_store (location vs self._task_cas); test_a_handle_naming_another_cas_is_refused_not_read_from_this_one red then green. Earlier: Codex round (2026-10-02): read against gcp_batch/runner.py run_phase grader source selection, GcpBatchRunner._tree_store and job_logs.phase_storage; test_a_legacy_source_mid_copy_is_read_from_the_batch_bucket red then green. Earlier: Codex round (2026-10-02): read against handle.HANDLE_SCHEMA_VERSION/upgrade_older_versions and job_logs.phase_storage; test_handles_with_trees_are_schema_3_and_v2_handles_upgrade_untouched and test_a_regrades_legacy_source_tree_opens_in_the_batch_bucket (client not closed) red then green. Earlier: U9 (2026-10-02): read against handle.tree_location and GcpBatchHandle.trees, manifest.tree_cas, gcp_batch/runner.run_phase (tree_cas writes, legacy source fallback), GcpBatchRunner._tree_store/_code_env/_materialise_digest, factory tree_cas, job_logs.phase_storage, content_store_sweep.configured_content_stores, infra/gcpbatch runner_cas_trees/worker_cas_trees/worker_cas_read; -cas versioning and lifecycle read live; test_gcp_batch_trees.py, the two run_phase tree tests, test_phase_trees_open_where_the_handle_says, test_the_batch_bucket_leaves_the_sweep_once_its_trees_are_migrated and cas_trees.tftest.hcl red then green. Earlier: OKF sweep (2026-10-02): read the boot image, purge delete, shared Compose validation and source token passages against ports/storage.py, adapters/gcs_storage.py, services/api run_purge.py, Makefile, scripts/bake_batch_boot_image.py, infra/gcpbatch/main.tf, gcp_batch/runner.py, source_token_channel.py and adapters/local_runner.py. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no claim here names."
    details: "Pin move 056edc7f (2026-10-09): the GPU paragraph names the pinned fork as 056edc7f, still carrying #637 since 2b214569. Earlier: Skill overlays (2026-10-08): the Submit reads admission files only paragraph now says the VM also fetches each listed skill overlay beside its bundle and refuses an undeclared one. Earlier: Regrade button (2026-10-07): the grader-only regrade section names the operator's Regrade as the action that grades a crashed Batch grader's retained output. Earlier: Run-group retry panel (2026-10-07): the grader-only regrade section says an operator's Retry failed now reruns the agent for a crashed Batch grader. Earlier: Pin sentence only (Harbor pin 66d96fd4, 2026-10-07): the paragraph names the current pin. Earlier: Pin sentence only (Harbor pin b7a9016d, 2026-10-06): the paragraph now names the current pin and says it carries #637 since 2b214569. Earlier: Handle row only (2026-10-05): the handle paragraph says the one-time read of a handle.json on the VM disk is removed. Earlier: EC2 lane retired (2026-10-05): the hosted VM's allowed lanes read gcpbatch alone. Earlier: Signed-primary inspection (2026-10-04): scope is the new signed-primary paragraph in Verified runner adoption. Preserved main CAS attestation: CAS as sole source (2026-10-03): once GE_GCPBATCH__LEGACY_TREES_MIGRATED is set, ingest (_tree_store) and the log reader (phase_storage) read pre-U9 trees only from the CAS; the grader VM's regrade-source probe is unchanged. Earlier: Capacity handle compatibility (2026-10-03): schema 5 protects the resumed VM-slot marker; all three phase-capacity helpers refuse newer schemas before writing. Scope is the final handle paragraph. Earlier: Ordinary non-quota advances return RUNNING after persisting an unconfirmed recorded hold; they keep the target, original clocks and no preparation pause. Recovery, accepted-target adoption, deadline and cancellation tests cover unavailable clients, reserve-first disabled, missing zones and timed-out deletes. CE POV and independent Sonnet 5.5 adjudication agreed on this narrow guard without a no-client exemption. Earlier: Docs folded into okf (2026-10-03): the source image approval and source-build networking links now point at the OKF notes those pages became (okf/architectures/source-image-approval.md, source-build-network.md). No other text changed. The frontmatter drops docs/benchmark-onboarding.md (source, superseded) and docs/implementation/central-image-registry.md (cover path); that ledger was AWS Batch history plus acceptance records and was not ported. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; GPU host setup key pin (Codex security review, PR 641): the GPU section names the pinned key digest; read against client.GPU_HOST_SETUP. Earlier: Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no two-VM or GCP Batch claim here moved; read against the diff. Earlier: OKF sweep (2026-10-02): read the boot image, purge delete, shared Compose validation and source token passages against ports/storage.py, adapters/gcs_storage.py, services/api run_purge.py, Makefile, scripts/bake_batch_boot_image.py, infra/gcpbatch/main.tf, gcp_batch/runner.py, source_token_channel.py and adapters/local_runner.py. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no claim here names. OKF sweep (2026-10-02): boot image baking now names the bake script and Terraform image-family lookup instead of Packer and a timing claim; ObjectStorage.delete exists but purge never calls it; SourceDockerEnvironment is named for the GCP phase runner; the source token channel is described as opened only when a token source is passed, which the phase entry point does not do."
    status: pass
stale_after: "2027-08-29"
covers:
  - "infra/gcpbatch/job_identities.tf"
  - "infra/gcpbatch/team_operator.tf"
  - "packages/ge-core/src/ge_core/gcp_batch/handle.py"
  - "packages/ge-core/tests/test_gcp_batch_runner_live.py"
  - "packages/ge-core/tests/test_gcp_batch_compose_shape.py"
  - "packages/ge-core/src/ge_core/gcp_batch/usage.py"
  # Deleted in SN-U11; kept so a change at this path still maps here.
  - "packages/ge-core/src/ge_core/batch_scratch.py"
  - "packages/ge-core/src/ge_core/harbor/compose_networks.py"
  - "packages/ge-core/src/ge_core/task_resources.py"
  - "packages/ge-core/src/ge_core/harbor/source_environment.py"
  - "packages/ge-core/src/ge_core/harbor/batch_evidence.py"
  - "images/batch-runner/Dockerfile"
  - "scripts/build_batch_runner_image.py"
  - "packages/ge-core/src/ge_core/harbor/ge_docker_backend.py"
  - "packages/ge-core/src/ge_core/harbor/team_environment.py"
  - "packages/ge-core/src/ge_core/harbor/role_relay_agent.py"
  - "packages/ge-core/src/ge_core/harbor/role_relay.py"
  - "packages/ge-core/src/ge_core/harbor/role_relay_git_hook.py"
  - "packages/ge-core/src/ge_core/gcp_batch/shape.py"
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/benchmark-onboarding.md"
  - "docs/implementation/central-image-registry.md"
related:
  - "okf/architectures/content-addressed-storage.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/runbooks/benchmark-onboarding.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
  - "okf/schemas/task-toml.md"
implements:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
supersedes: []
---

# Two-VM GCP Batch Execution Architecture

## Compute API connection reuse

The shared capacity and reservation clients retain up to 100 idle HTTPS connections per host in each Compute REST transport. Connections open on demand; this cache size does not limit workers or trials. Placement probes can issue several requests per run. Excess returned connections are closed, and worker shutdown or client-bundle replacement closes the transports and releases their pools.

## Architecture Overview

The Two-VM GCP Batch Execution Architecture provides cryptographic isolation, anti-cheating guarantees, and credential segmentation for untrusted agent evaluations. By physically decoupling the **Agent Interaction Phase** from the **Rubric Verification Phase** across distinct Google Cloud Platform (GCP) Batch virtual machines, the platform guarantees that agent processes can never inspect evaluation code, observe gold reference solutions, or tamper with scoring logic.

```
                                  GCP BATCH EXECUTION TOPOLOGY

     ========================== PHASE 1: AGENT VM ==========================
    |                                                                        |
    |   Resident Boot Image: ge-batch-<dataset> (Pre-baked Docker layers)    |
    |                                                                        |
    |   +----------------------------------------------------------------+   |
    |   | Runner Container (batch-runner@sha256)                         |   |
    |   |                                                                |   |
    |   |   1. Pulls task bundle from CAS (SHA-256)                      |   |
    |   |   2. Starts Agent Container (<dataset>-env:<version>)          |   |
    |   |   3. Injects Agent Credential (e.g. AGY / Claude OAuth)        |   |
    |   |   4. Pushes live step batches to its job's live/ prefix in GCS |   |
    |   |   5. Collects explicitly declared artifacts (e.g. /workdir)    |   |
    |   +-------------------------------+--------------------------------+   |
    |                                   |                                    |
     ===================================|====================================
                                        |
                             Artifact Hand-off via CAS
                             (e.g., solution diff, output files)
                                        |
     ========================= PHASE 2: GRADER VM ===========================
    |                                   v                                    |
    |   Resident Boot Image: ge-batch-<dataset>                              |
    |                                                                        |
    |   +----------------------------------------------------------------+   |
    |   | Runner Container (batch-runner@sha256)                         |   |
    |   |                                                                |   |
    |   |   1. Mounts Phase 1 artifacts into verifier sandbox            |   |
    |   |   2. Builds per-task verifier (tests/Dockerfile) on top of     |   |
    |   |      resident grader base (<dataset>-grader:<version>)         |   |
    |   |   3. Injects Judge Credentials (e.g. REWARDKIT_JUDGE)          |   |
    |   |   4. Executes tests/test.sh calling RewardKit                  |   |
    |   |   5. Emits CTRF reward.json & reward-details.json              |   |
    |   |   6. Writes done.json; ingestion grants batch_attested         |   |
    |   +----------------------------------------------------------------+   |
     ========================================================================
```

## Core Execution Lifecycle

### Phase 1: The Agent Virtual Machine
1. **VM Provisioning**: GCP Batch provisions a compute instance (typically `n2-standard-4` or spot instance) utilizing a pre-baked resident boot image (`ge-batch-<dataset>`). Its pd-balanced boot disk is `GcpBatchSettings.boot_disk_gb` (50 GB; Google's stock Batch image is 30 GB, an apex world asks 20 GB) unless the launch names `sandbox.disk_gb` (30..2000 by shape, capped at the estate's `boot_disk_gb_max`, 500, at preflight; ticket 415). Since 2026-11-14 (#1785) a named disk replaces that default as the floor of the derived disk below, so the VM gets the larger of the named disk and what the task needs; before, it replaced the derived disk even when smaller. The settled disk is stored as `GcpBatchHandle.boot_disk_gb` (the job's own disk travels as `job_submissions.sandbox_disk_gib`), and the agent phase's Batch request and the runner's `SSD_TOTAL_GB` placement fit read it; retries keep the source job's disk. Since 2026-12-02 (STA-170) the grader phase's request and placement fit read `GcpBatchHandle.grader_boot_disk_gb` instead when it is set. That disk is the agent's disk plus twice the agent tree's logical bytes rounded up to a whole GB, at most `boot_disk_gb_max` (`shape.grader_boot_disk_gb`). The size comes from the tree's layer manifest, read when the job advances to its grader, or at submit for a regrade-only job's source tree. The sizes are summed off the event loop one entry at a time without building the entry list (`layer_manifest.manifest_logical_bytes`), through the parser `decode_layer_manifest` reads entries with: a 29 MB manifest of 1,000,000 empty directories takes about 0.5 s and 28 MiB, where decoding it whole held about 600 MiB of the shared worker (Codex security review, 2026-12-03). The sum refuses a manifest that does not parse or records an invalid size. It skips the decoder's per-entry path, field, digest and mode checks and its canonical-form check, which never change a size, and ingest's decode still refuses such a manifest. An empty tree, a manifest that is missing, does not parse or records an invalid size, an agent disk already at the cap, or a handle saved before the field leaves the grader on the agent's disk. Any other storage fault in that read raises, as the advance's other reads do. Group sizing counts the same disks: a regrade-only child's `launch_need` adds its source tree (an unreadable one keeps no need), and `handle_boot_disk` names a regrade-only job's grader disk and every other job's agent disk. Before, every grader booted on the agent's disk. The grader stores the agent tree and Harbor's regrade copies its `/app` again, which filled the 50 GB disk under trial 3a9217b9 on 2026-12-01. Since 2026-11-14 (#1890) the worker's group-sizing path counts the same disk, and since 2026-11-16 (#1898) each sibling's own: `GcpBatchRunner.launch_need(spec)` runs `submit`'s own shape rule and returns the agent phase's need and the settled disk, which the worker stores once per child job in `job_launch_needs` and sums per quota row (`worker-loop.md`, "Run-group placement waves"). A sibling with no kept need (its shape refused, or a read fallen back) counts on the group's type at the deciding job's disk: the disk its handle names on a re-pick (`handle_boot_disk`), its kept need's on the seed, else its `disk_gb`; a refused one's `submit` then refuses it with the reason. Before, the seed counted every sibling at the seeding job's derived disk (`launch_boot_disk`) and the re-pick every sibling at the deciding job's handle disk. A baked image must be baked at or below the disk it will boot on. With `GcpBatchSettings.external_ip` (`GE_GCPBATCH__EXTERNAL_IP`, off by default, on in the deployment since 2026-11-10) the VM takes a temporary public address and its traffic skips Cloud NAT; it then draws one address from the region's `IN_USE_ADDRESSES` row, which the same placement fit counts. Ingress is denied by the VPC either way. Since STA-66 the compute usage books price that address as one more part of the attempt's estimate once the daily sync has stored its price; until then the estimate leaves it out (`compute-usage-metering.md`).
   Since 2026-10-29 `ge_core/gcp_batch/shape.py` derives, from each task's `task.toml` and the
   registry bytes of its images, the boot disk (twice the compressed image bytes, four times when the
   task's separate verifier environment is built on the grader VM, + twice the declared
   storage + 20 GB, held to the estate cap and then raised to the default or the named disk, and
   derived when the task has image bytes or declares storage (storage alone counts since
   2026-11-14; before, a task with no readable image bytes kept the default). Since 2026-12-03
   (STA-170) declared storage counts twice in the disk a launch gets, for the sandbox's layer
   and Harbor's host copy of a collected folder, which together filled trial 3a9217b9's 50 GB
   disk on 2026-12-01; before, it counted once. The refusal still counts storage once: a task
   is refused before launch only when factor x image GiB + storage + 20 passes the estate cap.
   From 1614a8620 until this fix the refusal counted storage twice too, which refused tasks
   sized on purpose to fit about 240 GB of storage. Such a task now launches on the cap and
   can still fill it; a copy lost that way fails the run as `artifact_collection_failed`.
   Only GCP Batch sizes a disk, so only GCP Batch launches are refused; local lanes
   use the host's disk. The agent of a task its account has run before also gets at least the largest
   measured agent-phase peak + 20 GB, at most the estate cap. The worker stamps the launch's
   `agent_disk_peak_gib` with the largest `disk_peak_gib` any agent phase of the same task
   recorded in the account the launch is metered to (the job's `submitted_by`), over every
   agent and model, whether or not the job succeeded (`ge_worker.metering.measured_agent_disk`).
   Another account's runs never count, since they would raise what this account pays.
   `shape.measured_boot_disk_gb` then raises the disk to that peak + 20 GB of headroom (the
   peak is the whole disk's use, OS included). A run-group child launches instead on the disk
   its kept need counted (`kept_boot_disk_gb`, from `job_launch_needs.boot_disk_gb`), so a
   peak a sibling records between keeping that need and the launch never changes it. A regrade's
   grader-only launch runs no agent and keeps its own disk.
   Every phase ships a
   `disk.json` in its job dir with the disk's used GiB after staging, before the image-build cleanup
   and at the end, and its size, kept out of `done.json` because a worker's `PhaseDone` refuses
   unknown keys), the machine type (the agent phase's also from its environment Compose, below),
   and each phase's `maxRunDuration` (build + agent or verifier
   timeout, times Harbor's multipliers, + 1,800 s of measured overhead; never below the 4 h
   `max_run_seconds`, refused above Batch's 14-day ceiling, 7 for FLEX_START and A3). The limit
   rides `GcpBatchHandle.run_seconds`. Since 2026-11-01 a job running one trial at a time gets the
   cheapest type in the configured family, highmem included, that holds what the phase runs plus a
   2 GiB host reserve (`shape.HOST_RESERVE_MIB`), when the phase declares both CPUs and memory;
   one declaring only one of them keeps the configured floor, since Harbor leaves the other
   unlimited (4 tasks run in the 60 days to 2026-11-01 declared memory alone). A grader with several
   verify passes counts as declaring both only when every pass does. A job running several at once, as
   `shape.trials_at_once` reads its config, keeps at least the configured type, as every job did
   before. Its trials share that one VM, so each does not get its own declared size: CPUs are
   floored at the type's vCPUs and memory is not summed across trials. Since 2026-11-14 (#1785), when the
   launch names a CPU `machine_type`, that type is a floor: each CPU phase runs on the smallest
   type of its family with at least the named type's vCPUs and memory and the task's need
   (`sized_like(..., floor=True)`), a standard or highmem step or the named type itself. So a named
   `highcpu` type is kept when it holds the need and sized up otherwise, and a named
   `n2d-highmem-96` under a 128-vCPU task becomes `n2d-standard-224`. The job is refused
   (`GcpBatchRefused`, naming the type) when no type in that family holds both. A named type of a
   family with no `_FAMILIES` row (`c2`) runs as named only when `metering.shapes.machine_shape`
   shows it holds the need, else it is refused too, as is one whose memory is unknown (`e2-micro`).
   The named type counts as sized (`machine_type_derived`), so its fallbacks and the shapes its run
   group settles on are fitted to hold it, as a derived type's are; a shape that already is that
   type is its own fit. A measured grader peak never shrinks a phase of such a job. A GPU shape the
   launch names leaves its CPU phases sized from the configured family, a measured grader peak
   included, as in a GPU job naming none. Before, any named type won even below what the task declares, and a named GPU shape left
   its CPU grader unsized (no job named a type in the 60 days to 2026-11-14). A derived type's
   fallbacks resize within their
   family, smaller as well as larger. A group decision of the other kind, GPU against CPU, reaches
   a resized sibling as its candidate only, so the sibling keeps its own type, and the group's quota
   fit counts it on that type too ([the worker runbook](../runbooks/worker-loop.md), placement waves). A run group's sibling starts from the type the group's shared
   placement decision chose: the worker marks it `placement_machine_type`, so it counts as the
   group's choice, not the launch's, and a sibling that declares more still resizes (a group
   decided on a GPU shape sizes its CPU siblings from the configured CPU family, not from
   that shape; before
   2026-10-30 none did). A resized sibling reads each shape its group's observer answers fitted
   to its own type, the rule its fallbacks follow, so following the group neither grows nor
   shrinks it. A group placement zone must offer every type the siblings would launch there
   (#2157, [run-group placement waves](../runbooks/worker-loop.md#run-group-placement-waves-ticket-180)).
   Harbor's deprecated `memory = "16G"` and `storage = "20G"` strings are
   read in MB the way Harbor converts them. A task graded in place adds its verifier timeout to the
   agent phase. A regrade-only submit sizes its grader the same way. A configured family
   with no sizing row in `shape._FAMILIES` keeps the configured type instead of refusing.
   A task with `[[steps]]` counts every step in turn, as Harbor's `multi_step.py` runs them:
   each step's agent timeout (else `[agent]`'s) and verifier timeout (else 600 s) are summed,
   and each step's verifier environment joins the resource maximum. Separate verifier builds
   are summed apart from the task build: a phase graded in place builds both in turn and
   counts both, and a two-phase job counts the larger. An
   image behind several local aliases is counted once. A job whose trials (tasks x agents x
   attempts) outnumber the trials Harbor runs at once (the admitted `n_concurrent_trials` stamp, else
   the runner's setting, else 4; team jobs always force `at_once=1` and `n_concurrent_trials=1`, so `waves == trials`) runs them in waves, and each phase's limit counts every wave (`shape.trial_waves`). Both submit paths settle the shape in
   `GcpBatchRunner._submit_shape` before writing a manifest or the credential secret, so a
   refused task leaves nothing for terminal cleanup to miss.
   Since 2026-11-01 each phase is sized for what it runs. The agent phase holds the task
   environment, and every verifier environment too when graded in place; a multi-sandbox team job (`team-agent`) instead sizes the agent VM via `shape.team_vm_resources` to `n_agents * agent + hub + HOST_RESERVE_MIB` at `at_once=1` (below). The grader holds its
   verify passes: a separate verifier's own environment (the step's table, else the task
   verifier's, else a copy of the task's, as Harbor's `resolve_effective_verifier_env_config`
   resolves it) and a shared one's task environment. A separate verifier whose table declares no
   size runs with no Harbor limit, so its grader takes the configured type. Since 2026-11-11 the agent
   phase also counts its environment's Compose services, because `[environment]` `cpus` and `memory_mb`
   size `main` alone: `_derived_shape` reads `environment/docker-compose.yaml`, the one file Harbor passes
   to `docker compose`, beside `task.toml`, and `shape.with_compose` adds every service's `cpus`, `mem_limit` or
   `deploy.resources.limits` (times `scale` or `replicas`) through `task_resources.compose_demand`,
   which reads each service's limits with `task_resources.service_limits`,
   with `main` at the larger of its Compose limit and task.toml's. That sum is at
   least every service's `cpus`, which Docker refuses above the VM's vCPUs (a 2-CPU `main` earned an
   n2-standard-2 for tau-indian-banking's 8-CPU `docker` sidecar, 2026-11-11); a graded-in-place VM counts it
   too. Compose only raises the need: whether both of `main`'s sizes are declared stays task.toml's to say
   (`sized_for`'s `declared`), so a sidecar never gives a smaller VM than task.toml alone would, and memory
   the Compose adds above task.toml's carries the 2 GiB host reserve even where the base type is the floor
   (`reserve`). A GPU phase is sized by its GPU shape, so no CPU family is checked for it. A missing
   limit adds nothing (`compose_demand`'s `unlimited=(0.0, 0)`). Since 2026-12-24 (STA-1561) a service
   other than `main` that lacks a readable CPU or memory limit also sets
   `DeclaredTask.compose_unbounded`, and when the launch named no type, `shape.raised_for_unbounded`
   raises the agent need's vCPUs to those of the configured type (`GcpBatchSettings.machine_type`, not a
   run group's placed type), so the agent VM never has fewer vCPUs than the default machine's. Only
   vCPUs are asked for, so under a highmem default a job sized on a standard type can get less memory
   than the default. The missing limit itself is not counted: where the need already asks that many
   vCPUs, the unlimited service gets no extra room. It sets no `LaunchNeed.floor`, because a run group
   counts a floored need as one type and the runner may launch another. The team preview
   (`team_plans._agent_machine`) applies the same. `team-agent` does not: its pinned environment
   refuses a task that has `environment/docker-compose.yaml`.
   A limit that cannot be read (a variable Harbor
   fills, as `cpus: ${CPUS}` in sop-bench; zero; a number too large to convert) is skipped with a warning
   naming the service and field while every other limit still counts. A file that does not parse, or that
   cannot be read (over the read cap), keeps task.toml's sizes and logs a warning. The parse runs in a
   worker thread, since a worst-case admitted file takes about a second. A grader-only regrade starts no
   agent environment, so it neither reads nor counts the Compose. The grader does not
   count Compose yet: the file a pass starts depends on its verifier
   mode (a separate pass's `tests/` or `steps/*/tests/`, a shared pass's environment one), and
   `sized_from_peak` and the lowered limits know only `main`'s declaration. The grader's type rides
   `GcpBatchHandle.grader_machine_type` with no schema bump (an older worker ignores it and grades
   on the agent's type), and placement reads the requested and derived flags per live phase.
   For the grader only, the worker stamps the launch's `grader_peak` with the largest peak cores
   and memory the same task, agent and model's graders reached at their declared limits in jobs
   that succeeded, in the account the launch is metered to since 2026-12-03 (STA-170)
   (`ge_worker.metering.measured_grader_peak`; none after any out-of-memory kill),
   and `shape.sized_from_peak` sizes the grader to it in whole cores and GiB, never above the
   declaration, summed over the trials at once. The runner takes that type only when it holds less
   than the unmeasured one (`_holds_less`) and lowers a CPU or memory limit with it; a sum that
   refills or outgrows it, or a smaller type that still takes the declared limits (trials at once
   sharing it), keeps the unmeasured type with no limits, since a lowered limit is what marks the
   grade for the fail-closed check below. When the type it takes holds less than the declaration,
   `GcpBatchHandle.grader_limits` keeps the lower CPU and memory limits, and the worker that creates
   the grader's Batch job sets them in its env as `GE_BATCH_CONTAINER_CPUS` and
   `GE_BATCH_CONTAINER_MEMORY_MB` (`_limits_env`). No manifest carries them, so a worker without
   this change grades on the agent's type at the declaration rather than meeting a field its
   runner's strict `PhaseManifest` would refuse. The VM runner (`runner.container_limits`) puts
   them in Harbor's environment, and `GuardedDockerEnvironment` lowers Harbor's
   `_resource_value`, which both its Compose variables and its resources override read. Before
   2026-11-05 it lowered only `_effective_cpus` and `_effective_memory_mb`, so the override still
   asked for the declared CPUs and memory, and Docker refused a 4-CPU `main` on a 2-vCPU grader
   (job `52f6ad09`). Nothing enters Harbor's job config, so
   the evaluation identity does not move, and an agent phase always keeps its declared limits.
   A grader that ran under lowered limits keeps its grade only when its `usage.json` was read and
   shows a full OOM watch, no kill and no verifier timeout. A seen kill, a trial whose result.json
   records Harbor's `VerifierTimeoutError` (a lowered CPU limit can throttle a verifier past it), a
   missing or unreadable `usage.json`, or `oom_watched: false` all fail the job at the grader stage
   with the retryable reason `grader_lowered_limit_failure` (a `ge_core.retry_policy` row), so a
   run group's automatic retry regrades the retained output. The phase report gives that grader
   `FAILED`, though its Batch job succeeded, so its attempt closes as the platform's, not a
   completed one the user pays for. A recorded kill, timeout or
   `oom_watched: false` makes that regrade, and every later grader of the task, agent and model,
   run at the declaration; a missing `usage.json` records nothing, so its regrade runs lowered again.
   A standalone job shows the failure and is regraded by an operator's Retry.
   Every phase also records what it used: the runner samples `docker stats` for each trial's
   containers (grouped by compose project), `/proc/meminfo` and the boot disk's used GiB
   (`disk_peak_gib`, since 2026-12-03, rounded up since it sizes the next disk) every 5 s, reads the disk once more when sampling stops
   (Harbor collects a trial's files at its end), and counts Docker's `oom`
   events from before Harbor starts (`docker events --since` the sampler's start, so a kill before
   the stream opens is replayed; `gcp_batch/usage.py`; `oom_watched` turns false when that
   stream fails or ends before the phase does), then writes the peaks, the verifier timeouts its
   trials' result.json files record, how many trials it ran and how many recorded no agent output
   (which can end the job at its agent phase, below), the disk's highest reading and any lowered limits to
   `jobs/<id>/<phase>/usage.json` before `done.json`. The adapter reads it with
   `done.json` onto `PhaseRecord.usage`, and the usage books keep it
   (`compute-usage-metering.md`); a missing file records nothing and fails nothing.
   `PhaseUsage` (`gcp_batch/usage.py`) also carries optional `cas_read_bytes`,
   `registry_pull_bytes`, `registry_pull_bytes_by_region`, `net_rx_bytes`, and
   `net_tx_bytes` fields normalized before field coercion so missing, negative,
   out-of-range (`> 2**63 - 1`, PostgreSQL `BIGINT` bound), or
   malformed values (including floats, booleans, or null regional entries) become
   `None` without dropping unrelated phase data or measured zeros, while retaining
   consistent single-field payloads and clearing both `registry_pull_bytes` and
   `registry_pull_bytes_by_region` to `None` on malformed, negative, out-of-range, or
   conflicting registry totals/sums; alongside pure raw `/proc/net/dev` helpers (`vm_net_bytes`,
   `read_net_dev`, `net_dev_delta`) that skip `lo`, `docker*`, `br-*`, `veth*`, malformed
   rows, and newly appearing or missing NICs without a baseline, and clamp per-counter
   resets to zero, other virtual or overlay interfaces (`tun*`, `virbr*`, etc.) may
   still be included, so these raw NIC sums cannot independently establish a billable
   pull or Cloud NAT bytes. STA-987 stores the four VM-reported scalar totals on
   `compute_usage_measurements` at close as untrusted observations only and emits no
   transfer events or charges ([STA-987](https://linear.app/standard-environments/issue/STA-987)), and VM transfer billing awaits an
   authenticated source. `run_phase` fills them (STA-988) as described after the
   discovery helpers below.
   `RegistryImageResolver.observed_layer_bytes` (`gcp_batch/registry.py`, STA-984)
   prices Artifact Registry pulls only from what one image store reported fetching in
   one phase: Docker's 12-hex layer IDs or BuildKit's full blob digests, one
   `PullEvidence` per pulled reference and platform. It reads the manifest pinned by
   the reference's digest or by the digest the pull printed, never a tag as it stands
   now. It checks that the manifest bytes hash to that digest. Every descriptor in
   the index and the manifest must carry a full `sha256` digest and a nonnegative
   integer `size`, and every index entry a platform with no blank part. From an index
   it takes the one distinct manifest digest its exact-platform entries name; entries
   that repeat that digest are accepted. A manifest pulled with no index names no
   platform, so the resolver also reads its config blob by digest, checks that those
   bytes hash to the digest, and requires the config's `os`, `architecture` and
   `variant` to be the exact platform. It reads no config for an index's manifest. A
   pull counts only when each ID it reported matches exactly one layer digest and not
   the config. Each of its layers then bills at its descriptor `size` when no reported
   ID claims another size for that digest and one AR location alone reported it. A
   size claim comes only from a reported ID that matches exactly one layer, and not
   the config, in its pull's eligible manifest: pinned, hash-checked, well-formed and
   for the exact platform. The claim stands even when a different ID withholds that
   pull. A descriptor no pull reported claims no size. The caller passes one store's
   evidence for one phase, and each digest counts once per call. A pull is withheld
   whole, with its IDs listed, when it has a tag with no printed digest, an AR host
   written with a port, an unreadable, undecodable, altered or malformed manifest or
   index, a manifest with no index whose config is unreadable, altered, undecodable
   or names another platform, a blank or ambiguous platform, or an ID that matches no
   layer, two layers or the config. Other pulls keep their bytes. So a blob is
   withheld by itself when reported IDs claim two sizes for it, even if one of their
   pulls was withheld, or when another region or a non-AR host also reported it.
   Evidence `None`
   means the caller has no readable evidence, and the resolver then returns `None`
   without a registry request. An empty layer set means the store confirmed the image was
   already cached, so that pull is a verified zero. When only some pulls' output was
   readable, the caller records the rest as incomplete itself and passes only the
   confirmed pulls. No cache snapshot, configuration, manifest or NIC byte is ever
   priced (STA-998).
   `gcp_batch/runner.py` (STA-986) adds the pure discovery and host-owned evidence
   helpers upstream of `observed_layer_bytes` (with no NIC-cap helper). `_task_direct_ar_targets`
   derives executed roles from `image_sources.executed_build_roles` through a host-owned,
   link-free `TaskPath` view (skipping unused `tests/`, shared verifiers, shared steps,
   and undeclared `steps/*`, and gating `AGENT` verifier roles on `verifier_disabled`
   via `_active_direct_ar_roles` because graded-in-place `AGENT` jobs execute verifiers;
   skipping sibling `.yml` files, profiled services, building services, and `pull_policy`
   `never`/`build`, and restricting to `type: image` volumes when `volumes_only=True`).
   It resolves `${...}`/`$VAR` in a single pass, braces included, so the time grows with the
   text's length, via `local_runner.compose_interpolation_layers`
   (explicit `(child_env, service_env)` mappings: Docker client names, safe selectors,
   limits, and masked service-channel presence flags with no ambient host env or agent
   credentials, applying `[environment.env]` to `child_env` before overlaying `service_env`
   last to match `GuardedDockerEnvironment._compose_env_vars`) and keeps full-digest
   (`@sha256:<64-hex>`) strict AR refs with platforms validated via `registry._requested_platform`.
   `_host_owned_trial_files` and `_read_host_owned_evidence_text` restrict `task.toml`,
   `docker-compose.yaml`, `lock.json`, and `image-build-*.jsonl` reads (including
   `image_digests`, which `run_phase` confines to the current `job_id`, and `_lock_ar_refs`,
   which is discovery data rather than transfer proof) to host-UID regular files
   directly under host-UID roots opened with `O_NOFOLLOW` on every directory
   and leaf within `MAX_INGEST_JSON_BYTES`, skipping symlinks and nested subdirs such
   as `agent/`. `_source_build_pull_plan` reconciles host-owned `pull_candidates` by
   `builder` store ID into `SourceBuildStoreEvidence(builder, pulls, withheld, incomplete)`:
   a digest enters `PullEvidence` when `delivery == "confirmed"`, `source == "remote"`,
   `digest` is a full sha256, `reference` is a full-pinned approved ref, `platform` is
   valid, `"ingest"` precedes `"commit"` in `observations`, no earlier malformed line
   or builder conflict compromised history, and one supplier alone claimed that digest
   across prior and concurrent observations (preserving same-region, cross-region,
   non-AR, `local_oci`, and `unknown` conflicts upstream of `observed_layer_bytes`).
   Earlier proven layers stay counted once across later no-`ingest`, non-confirmed reuse
   rows in the same builder, while later ingested, confirmed, or malformed-observation
   claims from a conflicting or compromised source withhold the digest;
   unverified `delivery="unknown"` candidates and empty `pull_candidates` stay
   incomplete with `pulls=None` (never failing a run), distinct from an explicit
   `delivery="cached"` zero-layer `PullEvidence`.
   `run_phase` collects the transfer counters into `usage.json` (STA-988).
   `cas_read_bytes` sums `bytes_read` over the phase's distinct task and tree CAS
   adapters, `None` when one has no count. `net_rx_bytes`/`net_tx_bytes` are
   `net_dev_delta` of `read_net_dev` at the phase's start and before `usage.json` is
   written (the runner shares the host network), `None` when either read fails.
   Each nonempty `stage_images` call checks the store and platform with `docker info`
   before pulling. An unreadable store, a missing `io.containerd.snapshotter.v1`
   driver entry or a malformed platform leaves the evidence unknown. Staging
   continues. The runner reads `docker pull` stdout line by line without `--quiet`,
   leaves stderr on the VM log and kills the pull at its 1800 s deadline.
   A nonzero exit fails staging. On the containerd store (QA-STA-988-STORE,
   2026-12-18) `Download complete` means fetched and `Already exists` means cached.
   Each layer needs exactly one of those outcomes, even alongside progress lines
   such as `Pull complete`. With no layers the runner requires `Image is up to date`.
   That status conflicts with `Downloaded newer image` or a fetched layer.
   Conflicts, distinct reported digests and unrecognized lines withhold the pull.

   Hosted operator and `start.sh` phases leave both registry fields unknown because
   the separate operator pull and launcher-managed pulls bypass staging.
   For ordinary Harbor phases, `_registry_pull_bytes` calls `observe_registry` once
   per store with available evidence, grouping staging pulls separately from each
   `_source_build_pull_plan` builder. Withheld pulls or layer IDs, incomplete
   builders and unavailable store evidence leave both registry fields `None`,
   even beside confirmed bytes (STA-988 ruling of 2026-12-21). With an approved
   AR pin, a discovered build log that the host reader rejects or a malformed
   JSON row leaves builder evidence incomplete even without a builder name.
   Each AR reference from `_lock_ar_refs` or `_task_direct_ar_targets` must match
   a staging pull after resolving local aliases. A platform returned by
   `_task_direct_ar_targets` must also match that pull's platform. A missing
   match leaves both fields unknown. Otherwise the runner writes the per-region
   bytes and their sum. `main` supplies the resolver with `google.auth.default()`
   credentials. A registry collection exception leaves both fields unknown
   without failing the phase.
   `usage.json` sits in the shared `jobs/` scratch (item 5 below), so the adapter holds its
   `disk_peak_gib` to the disk the phase launched on, read from the worker's own handle. No disk
   reports more than its size, so a real reading never changes, and a forged peak raises the
   account's next agent disk by at most the 20 GB headroom per run instead of to the estate cap.
2. **Container Launch**: The runner container initializes the agent container (`<dataset>-env:<ver>`).
3. **Credential Scoping**: Only agent-scoped credentials (e.g., OpenRouter API key, model gateway token, or subscription OAuth session) are injected into the agent environment. The agent container never holds judge credentials or rubrics, except for a task graded in place (below), whose verifier runs on this VM, or a task whose own Compose file writes a judge name into `main`, which nothing refuses. A task's Compose services are the other holder: the runner offers them the judge's names through `service-channel.json`, and Compose substitutes a name wherever the task's file writes `${NAME}`, so a simulator runs on this VM beside the agent.
4. **Execution & Streaming**: The agent harness interacts with the environment tools and shell. The runner monitors execution and streams trajectory chunks back to the central platform.
5. **Artifact Extraction**: Upon completion or timeout, the runner extracts only the file paths explicitly declared in `task.toml` under `artifacts = [...]`. These files are hashed, bundled, and uploaded to CAS. Since 2026-10-28 the job dir ships through `put_run_tree`: a link to a file inside its own trial (or, outside any trial, in the folder) ships as that file, and any other link, socket or fifo is left out and listed in the tree's `unshipped-paths.json`. Before, one such link lost the run (2aa783dd, 0d6d24b8, 184d873d). Each phase's `done.json` also names the Harbor its VM ran (`harbor_commit`); the adapter copies it to the phase's `PhaseRecord`, and ingest stamps the grading phase's commit on each trial as `_ge_harbor_commit`.

### Phase 2: The Grader Virtual Machine
1. **VM Provisioning**: GCP Batch provisions a clean, isolated grader instance running the grader image family, sized for what the grader runs (Phase 1's sizing paragraph). The grader starts at the agent's final candidate and zone and never moves the run group's placement decision. After a successful reservation insert it keeps its hold and creates, even while the agent group's decision reads a zero wave (2026-09-28; placement itself is in the worker runbook's run-group placement section).
2. **Verifier Build**: The runner mounts the Phase 1 CAS artifacts into the workspace and builds the task verifier (`tests/Dockerfile`) on top of the resident base image (`<dataset>-grader:<ver>`).
3. **Judge Ingestion & Execution**: The runner injects LLM judge credentials (`REWARDKIT_JUDGE`, `OPENAI_API_KEY`, etc.) and executes `tests/test.sh`.
4. **Scoring & Reward Packaging**: RewardKit executes deterministic checks, heuristic evaluations, or LLM-based rubric grading, emitting structured `reward.json` and `reward-details.json`.

## Resident Boot Disk Image Baking

To eliminate cold-pull container latency during distributed batch runs, Standard Environments implements a resident boot image baking workflow:

- **Golden Image Family**: `scripts/bake_batch_boot_image.py` (the `bake-batch-boot-image` Makefile target) resolves `batch-debian-12-official` to its concrete source image, snapshots the baked disk into the `ge-batch-<dataset>` image family, and stamps its source image, flags (`--disk-gb`, `--sysbox`, `--kernel-6-12`), registry host, and digest-pinned refs into the GCE image's `--description` JSON (omitted with a warning if over 2048 chars). Because snapshots freeze `cloud-batch-agent`, pass `--rebake` to replay the recorded recipe onto a fresh `batch-debian-12-official` base (manual only, failing closed without a valid recipe; new task image pushes still require explicit refs). `infra/gcpbatch/main.tf` resolves each family with a `google_compute_image` data source.
- **Shutdown**: After the [shutdown event](live-events.md) the script checks the VM once. It proceeds to the snapshot only if the instance ID still matches, the VM is `TERMINATED` and the guest attribute `ge-bake/status` reads `ok`.
- **Pre-cached Layers**: All heavy base layers (`<dataset>-env`, `<dataset>-grader`, and `batch-runner`) are baked directly into the root filesystem.
- **Warm Start**: The runner still pulls each image by digest; with the dataset's layers resident on the boot image, that pull is a manifest check, not a download (`infra/gcpbatch/README.md`).
- **Sysbox (optional)**: `--sysbox` installs `fuse3` and Sysbox CE 0.7.1, pinned by sha256, before any image pulls, and fails the bake unless both Sysbox services run and dockerd lists `sysbox-runc`; a dataset whose tasks set `runtime: sysbox-runc` maps such an image to its org in `GE_GCPBATCH__DATASET_BOOT_IMAGES`, and without Sysbox on the host that environment fails to start.
- **Neutral kernel images (optional)**: `--kernel-6-12` on `scripts/bake_batch_boot_image.py` installs pinned Debian `bookworm-backports` `linux-image-cloud-amd64` (`6.12.95-1~bpo12+1`), `linux-headers-cloud-amd64` (`6.12.95-1~bpo12+1`), and pinned `gcc`/`make`/`dkms`/`ca-certificates`/`curl` and runs `update-grub`, allowing zero registry `refs` when baking a shared kernel image (`ge-batch-kernel-6-12`, resolved in `infra/gcpbatch` via `var.kernel_boot_images`, constructed via `startup_script`). When a task declares `[metadata.ge] host_kernel_min` (`"MAJOR.MINOR"`), `GcpBatchSettings.boot_image_for` picks the lowest `GE_GCPBATCH__KERNEL_BOOT_IMAGES` entry (duplicate normalized keys are refused at settings load) whose numeric `(major, minor)` tuple is `>=` the requirement (overriding `dataset_boot_images`); malformed declarations or unmet requirements fail closed (`GcpBatchRefused`, `InvalidHostKernelMin` is never swallowed by `_derived_shape`), and both agent and grader phases inherit the resolved `boot_image` from `GcpBatchHandle`. Tasks without `host_kernel_min` keep the default `dataset_boot_images` / `boot_image` selection.

Repository digest aliases in a phase manifest must match their mapped manifest
digest before staging or overlay construction. A mismatched or unpinned target is
refused; bare `sha256:` image-ID aliases keep their separate lookup behavior.

## Runtime Metadata Compatibility Gate

Task rows may carry derived runtime metadata for verifier mode, explicit steps, and image references. These fields accelerate GCP Batch admission, but they are not authoritative task content; the immutable task bundle in content-addressed storage remains authoritative.

Strict enforcement is disabled by default. When any derived runtime field is absent, a task with a stored archive is admitted without the derived checks and the remote runner pulls that archive from CAS. A task without a stored archive is still refused because there are no task bytes to execute.

This compatibility behavior is necessary while the database and authoritative ingestion artifacts can live on different machines. `ge-ingest task-runtime-backfill` must not be an execution prerequisite on a host that does not own or cannot reach the authoritative task artifacts.

Set `GE_GCPBATCH__REQUIRE_TASK_RUNTIME_METADATA=true` to restore fail-closed enforcement. In strict mode, missing fields produce `task runtime metadata is not indexed`; any backfill must run from an artifact-capable ingestion environment.

Strict mode should become the default only after all active catalog tasks are indexed during ingestion, deployment can verify complete coverage, and missing-index counts are observable. Until those conditions hold, the derived index is an optional optimization rather than an admission boundary.

### Submit reads admission files only (2026-09-29)

The gcpbatch run-group submit no longer materialises bundles on the control
plane: `resolve_run_group_sandboxes` reads each task's `ADMISSION_FILES` through
its manifest (`admission_view`), and the Batch VM still fetches its own bundle
(`gcp_batch/runner.py` `materialise_bundle`), and beside it each skill overlay the
agent or grader manifest lists in `skill_overlay_digests` (2026-10-08); an overlay the
manifest does not list is refused at setup. `ge-ingest task-runtime-backfill`
(through `facts_from_storage`) and the worker's index sweep read the same view and
have no whole-bundle fallback for source builds or tarballs. The backfill also
reads `[metadata] case` and the declared limits from that view's `task.toml`, and the
instruction's size from its manifest with no file read. Since
SN-U11 (2026-10-01) the worker keeps no phase tree at all: ingest reads the
shipped manifests from the bucket (below).
Submission applies ingestion's existing task-wide Compose validation to legacy
stored bundles before image mapping or publication, preserving role-specific
egress and dedicated-verifier permissions. The worker checks the pinned task
again before Batch creates a VM for a new phase. Image, worker capacity and
provider quota holds do not repeat that check. Named-recipe discovery uses the same
bounded YAML parser before traversing service build options.
Compose validation runs in a worker thread, drained before its view closes on
cancellation. Source approval and the runtime backfill's task.toml reads run in worker
threads too, since both grow with the step count. A selected build dependency requiring an unresolved Compose argument
is refused before image mapping or publication; inventory does not consult the
controller environment for authored argument values.
This includes key-only arguments without usable Dockerfile defaults; earlier ARG
defaults resolve lazily for selected dependencies under the image-analysis bounds.
Ordinary prebuilt roles skip unused default recipes before fetching them, while
on-demand and explicitly named sidecar recipes retain their file caps.
Derived image analysis is bounded before token, edge and substitution results are
retained: 262,144 work items, 2,048 distinct references, 8 KiB per reference and
4 MiB of candidate bytes per task. Group admission allows 1,048,576 work items,
32,768 distinct references and 32 MiB of candidate plus retained reference bytes,
inspecting and draining at most 16 task results at a time. Exceeding a bound refuses
the whole submission; no task or reference list is truncated.
Unindexed group tasks reuse inspected references for runtime metadata. Retained
group facts contain only source-presence, reference strings, approvals and runtime
metadata; the admission view and its source recipe paths are not retained.
`sandbox_image_admission` owns these compact facts and the accounting ledger shared
with Docker, including candidate-byte charges before task facts are retained.

## Multi-step and shared-verifier tasks run as one phase (2026-10-12)

The grader phase is a Harbor regrade of the agent's recorded output. At launch, a task
with `[[steps]]` (each step's verifier runs in the one shared container, between agent
steps), one whose verifier resolves to `shared` mode, or a multi-sandbox team job
(`team-agent`, whose shared verifier grades the hub's repository and board state in place)
is graded in place instead; until
2026-10-15 Harbor could regrade neither multi-step nor shared-mode tasks, and since then a recorded trial regrades later
(below).
Until 2026-10-12 admission refused both. Now `resolve_sandbox` and
`resolve_run_group_sandboxes` mark such a task with the `graded_in_place` sandbox
kwarg (`regrade.regrade_reasons`, from the bundle's task.toml or the task's indexed
`runtime_has_explicit_steps` and `runtime_verifier_environment_mode`), which
`job_submissions.sandbox_graded_in_place` keeps and every rerun copies. The runner
then writes only the agent manifest with its verifier left on, records
`GcpBatchHandle.graded_in_place` (handle schema 6), settles the job when the agent
phase's `done.json` lands, and reads the agent tree as the job's output
(`phase_tree`, `collect`, from `GcpBatchHandle.grading_phase()`). Ingest attests such a job from that one tree: `batch_evidence._job_reason` checks the agent record alone, and each trial needs only its own `result.json` (`batch_grader_incomplete` otherwise), with no source-trial comparison; as on the local lane, that record carries the agent's errors too, so an agent timeout is scored by `attempt_outcome`, not refused at ingest. That is how `harbor run` grades the task on a single
machine, so the judge role reaches the verifier on the agent VM: inside the agent's
own container for a shared verifier, where a later step also runs. A failed in-place
job is rerun whole on retry, even when only its verifier failed (stage `grader`;
`run_group_retries._is_grader_regrade` checks `sandbox_graded_in_place`). Since
2026-10-15 the run-group Regrade offers such a job when it kept its trial and grades that
trial (`_operator_regrade_candidates`); one that kept no trial is offered Retry only. The trial's Regrade button and
`retry-grading` use Harbor's own rule instead (2026-10-15,
`regrade_policy.harbor_regrade_refusal`): a multi-step or shared-mode task is
still graded in place at launch but can be regraded afterwards from its retained
output, as a grader phase. A shared-mode verifier is replayed there inside the
task's agent environment, rebuilt from the trial's container state records
(`run-submission.md`), which the in-place agent phase writes and ships with its
tree. A trial from before 2026-10-15 has no records: since 2026-10-18 (harbor-patches
#37) its shared steps keep their recorded verdicts (`carried_verdict`) and only its
separate steps are regraded, so it is no longer refused. The grader-phase evidence check (`batch_evidence._trial_reason`) then
requires that the regraded source trial is the agent's own run of the task it
recorded, and that the grader ran a task version the job's config names (live
ingest passes `results._configured_task_digests`, which maps each named manifest to
its version's Harbor digest, reading the stored manifest when a fork Update has since
stored that version's modes onto another one (`_stored_task_digest`), and keeps only
digests some version holds; a caller without them keeps the
grader-equals-agent rule), so the grader may run another version, and it compares
every step's `steps/<name>/artifacts/manifest.json` for a multi-step trial
(`regrade_policy.recorded_units`). A
launch marks each task by its own task.toml (`graded_in_place` is a per-task kwarg on
the gcpbatch lane row), so one benchmark can mix one-phase and
two-phase jobs. A step whose verifier runs separately (the code-review team tasks'
validator) is built from `steps/<name>/tests`, so that folder is a build role like
`tests/` (`image_sources.step_verifier_roles`): admission reads its Dockerfile, maps or
approves its images, and `SourceDockerEnvironment` builds it from the task root
(`task_build_role`). Admission still refuses an in-place task whose step verifier
needs GPUs, since the one VM is shaped for the agent's GPUs alone
(`sandbox._step_verifier_reasons`, both admission paths).

## An agent phase with no agent output ends the job (2026-11-19)

A split job's agent phase may run trials that record no agent output: no
`agent_result` on the trial, or on a step that ran an agent
(`regrade_policy.agent_outputs_recorded`, the rule Regrade applies). A task image
that never built is the usual case. Each phase's `usage.json` counts its trials
(`trials`) and those with no agent output (`trials_without_agent_output`,
`usage.agent_output_counts`). These counts steer the terminal outcome. When the agent
phase's two are equal and not zero, the adapter places no grader VM
(`gcp_batch_runner._no_agent_output`). It records `GcpBatchHandle.settled_at_agent`,
settles the job and reads the agent tree as its output, as for a job graded in place
(`GcpBatchHandle.agent_only`, `grading_phase()`, `batch_evidence._job_reason` and
`_agent_only_reason`). The VM writes `usage.json` before `done.json`, and the
adapter reads it only once it has read `done.json`. No `usage.json`, or one from a VM
without the counts, keeps the grader hand-off. The counts are not in `done.json`
because the deployed worker's `PhaseDone` refuses unknown keys.

Before this, the grader's regrade refused every such trial with Harbor's
`RegradeError`, and ingest stored that error in place of the real failure. On the
gcpbatch lane the trial now keeps Harbor's own exception, `TaskImageBuildError` for
a failed build. The job fails at stage `agent` with the attempt's classification
(`task_image_build_failed`, not retryable), so no automatic second attempt runs. The
local lanes have no grader hand-off and are unchanged. A job where only some trials
lack agent output still goes to the grader, and its other trials are graded there.
A finished two-VM trial whose verifier started can be attested without a reward when
its recorded exceptions all come from Harbor's exhausted-budget cause. It still needs
the phase, source, task and manifest bindings. Live ingest and CLI import require
the verifier sidecars to have been checked before assigning zero when the verifier
wrote no reward or grading failure (STA-345).

Since Harbor 0.28 (pinned 2026-12-06), a one-step regrade copies the agent's error onto
the grader's record once the verifier has finished. `batch_evidence._grader_raised`
reads an error with the type and the recorded time of the agent record's own error as
that copy. Any other error there is the grader's own, one with no recorded time included,
and marks the trial `batch_grader_incomplete`. A copied error does not, so ingest keeps
the grade when Harbor counts that error's reward, as for a timeout or a context or output
limit, and fails the attempt when it does not, as for a non-zero exit or a rate limit.
Such a failed attempt no longer shows the Grades panel's warning that its evidence
validation failed. Retry grading reads its criteria files by the same rule. Before
STA-1564 every copied error was read as the grader's, and a graded run whose agent ran
out of time was stored as `verifier_not_scored`.

On gcpbatch, a job ended at its agent phase attests only failure records; any record
there that carries rewards or agent output is marked `batch_grader_incomplete` and is
not scored, and so is one where no record, the trial's own or any step's, carries an
`exception_type` that is nonblank once trimmed.

## A failed artifact collection fails the agent phase (2026-12-02, STA-170)

Harbor treats artifact collection as best effort. A copy that errors, such as a full
boot disk while `/app` is copied (2026-12-01, trial 3a9217b9), only writes a `failed`
row to the trial's artifacts manifest, and the phase still exits 0. Harbor's regrade
refuses such a record ("collection failed in the source trial"), and a missing or
unreadable manifest too. The agent phase's `usage.json` now counts
(`trials_with_failed_collection`, `usage.failed_collection_count`; a grader phase
records 0 and reads no manifests, since nothing reads its count) the trials whose
agent recorded output with no exception at the top or in any step, but whose record the
regrade would refuse (`regrade_policy.collection_failed`). A unit's manifest (the trial's,
or each step's) is missing or unreadable (a byte-order mark, or a row Harbor's
`ArtifactManifestEntry` refuses, makes it unreadable), has no row for the convention
artifacts dir Harbor collects in every trial (`/logs/artifacts`), or a copy's latest row, keyed by service,
source and destination as Harbor keys it, is `failed`. A trial whose own run raised is
left out, since Harbor also collects from its dead container and its exception is the
cause. When every trial of a split job's agent phase either lost its copy this way or
recorded no agent output, and the no-agent-output rule above did not settle it, the
adapter places no grader VM, marks the agent phase FAILED and fails the job at stage
`agent` with `artifact_collection_failed`. It also records `settled_at_agent`, so
`collect()` reads the agent tree and ingest stores each trial and its page. Evidence
refuses them as `batch_phase_not_succeeded`, so none is scored. A re-poll of a job its
agent phase settled reads its stored decision back (`_settled`) instead of deriving it
again. A packed job with only some trials lost still
goes to the grader: its other trials are graded, and the lost ones are refused there.
Since STA-170 P4, ingest stores each lost trial, in either case, as a failed attempt in
the agent phase with code `artifact_collection_failed`. It finds the lost copy in the
trial's agent-phase record and folder (`regrade_policy.collection_lost`,
`classify_collection_lost`). Before that, a packed job's lost trial was stored as
`verifier_not_scored`, a settled job's lost trial was stored with no failure code, and
the group offered Regrade, which Harbor refuses. Now it offers
Retry failed (`run-outcome-classification.md`). That reason's retry-policy
row is `platform_failure` and not automatic, because a rerun on a disk of the same size
would most likely fail the same way. Only an operator's Retry failed reruns it. The
user still pays for the attempt's compute, as before this change: `metering/payer.py`
lists the reason in `USER_PAID_REASONS`, which overrides the `platform_failure` kind's
platform payer, because an agent that fills `/app` itself also ends this way. Evaluation
statistics still count it as a system failure (`failure_class`). A job graded in place
was graded on its VM and is unchanged.
The local lanes are unchanged too, since they grade in the same trial that collected
the files.
No `usage.json`, or one from a VM without the count, keeps the grader hand-off.
Before this, the job reached the grader and failed there as `batch_grader_incomplete`
(`verifier_not_scored`), with no sign that the agent phase had lost its files.

## Grader-Only Regrade of a Foreign Job's Output (ticket 182)

A run-group retry for a `capacity_unavailable` failure in the grader phase
must not re-run the agent phase: its output is already retained -- but only
when the source structurally backs exactly one slot (one target, one
sample). A packed job holds several slots' trials and the run group records no
slot-to-trial link, so a multi-slot source takes the ordinary agent-replacement
path instead (`_is_grader_regrade`). A phase whose Batch job ends FAILED reports its own
phase as the stage (`batch_job_failed`, not automatically retried). Since 2026-10-07
an operator's "Retry failed" reruns the agent for a crashed grader, like any failed
run (`run-submission.md`, "Retry failed reruns every failed run"), and an operator's
Regrade grades the retained output again without the agent ("Regrade is its own
button and its own action"). From 2026-09-30 until then Retry failed itself regraded
the retained output; before 2026-09-30 it fell to
the worker's `run_result_missing`/`agent` default and reran nine finished agents.
`submit()` detects a request whose
`harbor_job_config` has no `agents` and whose `source_jobs[].path` names a
`cas:<digest>:<job_id>` scheme (rather than the in-job
`SOURCE_PATH_PLACEHOLDER`) and routes to `_submit_grading_only`, which:

1. Writes only the grader-phase manifest, with `source_output_digest` and
   `source_job_id` set from the parsed reference, and `source_jobs`
   rewritten to the normal `SOURCE_PATH_PLACEHOLDER` the VM already knows
   how to resolve. The `job_id` component is load-bearing, not incidental:
   the retained tree's own directory layout is `jobs/<job that first
   archived it>`, and a replacement's `job_id` is a fresh UUID that never
   matches it, so `resolve_job_config` and `run_phase` (VM-side) resolve
   the source path against `manifest.source_job_id or manifest.job_id`
   rather than always `manifest.job_id` (Macroscope PR 244 review --
   omitting this made every regrade fail setup with "agent output has no
   job result"). A trial-level regrade (the task page's, or Add a judge) also
   names its trial on the `cas` source; the manifest carries it as
   `source_trial_name`, and the VM links only that trial into
   `source/one-trial/` for Harbor, so one attempt of a packed job is graded alone.
2. Merges sandbox images through the same reserved-name collision check
   (`sidecar_local_name`, platform images) a normal submit applies, so a
   regrade cannot silently replace the egress sidecar or a platform image.
3. Constructs the `GcpBatchHandle` already in the grader phase, with a
   synthetic `agent` `PhaseRecord` carrying only the retained `output_digest`
   plus `regrade_source_job_id` (the id that digest's layout actually uses)
   -- the same state a normal job reaches once its own agent phase
   completes, so placement (KTD5/KTD10/KTD13) needs no changes to place it.
   Ingest reads the source agent trial under that id too (#2524).

The agent phase is never placed for such a job. `RunHandle.retained_output_ref`
(`cas:<digest>:<job_id>`) is populated from `typed.agent.output_digest` and
`typed.regrade_source_job_id or typed.job_id` by the shared `_run_handle()`
helper whenever an agent phase has completed, so a later grader-stage
failure always has a durable, correctly-attributed reference to regrade --
not just a locally materialized directory a different worker instance
cannot reach, and not a job id that silently drifts across a chain of
regrades.

When the source has no ingested trial, a new grading replacement records its agent
outcome only after the source handle, successful agent phase, shipped tree, shim state,
task digest and unique trial result agree. Later replacements copy that outcome and
trial id. If this evidence cannot be verified, the outcome is unknown and the existing
source-evidence check applies (#2472); old replacements are not backfilled. This is
source evidence, not a `batch_attested` stamp for the replacement's grader. A storage
outage while reading it (the agent phase's manifest, or the trial's `result.json` and
`lock.json`) records nothing: the retry answers 503 "Can't reach task storage right now;
retry in a moment.", and the operator retries once the store answers. A missing file,
unparsable JSON, or a local symlink/non-regular file refused by `ge_cli_core.harbor.safe_read`
(`ConfinedReadRefusedError`, confined to the trial, phase, or job root across
`batch_evidence._read_json`, `_read_present_json`, `read_batch_handle`, artifact manifest
comparison, and cancellation checks) still records a final unknown or unattested outcome
rather than retrying forever.

Nothing of a finished phase is materialised on the worker since SN-U11
(2026-10-01): `_materialise`, its per-job `.materialise.lock` and the race it
guarded (a second poller seeing a half-written `agent/`, 2026-09-14) went with
the trees. Two pollers of one job each read the same manifests from the bucket.

## Security Invariants and Scrubber Guarantees

New Batch launches pass `GE_BATCH_SECRET_VERSION`, a Secret Manager reference.
The trusted runner fetches the role payload after startup; Batch receives no
resolved secret environment value to print in its Docker command log. Agent,
grader and regrade launches share this transport. Older payload environment
input remains accepted during rollout.


1. **Role credential delivery**: the runner projects agent and verifier credentials into their respective environments; a shared verifier grades in the agent container, and the trusted host receives both roles' payload.
2. **Log and Output Scrubbing**: All stdout/stderr streams and captured artifacts pass through regex-based credential scrubbers removing all tokens matching `*KEY*`, `*TOKEN*`, `*SECRET*`, or `*AUTH*`.
3. **Evidence Attestation**: ingestion checks the retained phase and trial bindings before marking `_ge_evidence_authority = "batch_attested"`; this stamp does not prove that a privileged verifier could not control its host. A regrade-only job has no agent phase of its own, so `_job_reason` checks its grader record alone and stamps `batch_regrade_agent_elsewhere`: a trial that finished grading keeps its per-criterion results, one that raised or has no verifier result reads no sidecars and names its failure from stdout, and neither reaches `batch_attested`, so the source job's agent model calls stay untrusted.
4. **The VM's identity is the runner's alone (454)**: every Batch job starts with a host rule,
   `METADATA_GUARD` in `gcp_batch/client.py`, that drops a bridged container's TCP to the
   metadata address (`169.254.169.254`), port 53 excepted because the VM's DNS answers there.
   The rule constrains bridged containers that cannot control their host. Harbor
   and Batch plugin jobs (which bind the Docker socket) also merge `cgroup-parent`
   into the host's Docker configuration after CA and optional GPU setup, require a
   Docker restart, and verify cgroup v2 and Docker's systemd driver. The guard then
   installs IPv4 and IPv6 host OUTPUT rules for TCP from the workload slice to the
   metadata addresses, with port 53 left available. Any setup or rule failure stops
   the job before the runner starts. The runner uses host networking in a separate
   slice so it keeps access for GCS and Secret Manager; review runners bind no
   Docker socket (`container_volumes=()`) and do not install this guard. The bridge
   guard retries for 30 seconds until dockerd has made the
   chain, checks before it inserts so a task retry adds no second rule, and fails the task
   before any agent starts if it never can. It holds no shell variable, because Batch
   substitutes them before the shell runs. Since 2026-10-28 task Compose permits
   `NET_ADMIN` for task-owned firewall rules and permits boolean `privileged`, `cgroup: host`,
   and validated stack `ulimits` in dedicated verifier definitions, as accepted by the
   principal for existing same-VM and separate-VM grading. The policy derives the verifier
   role from Harbor's resolved task or step definition, not the VM phase or image source.
   Environments with any allowlist, no-network, or `public`+`blocked_hosts` baseline or phase refuse `NET_ADMIN`, `NET_RAW`, and `ALL`
   in Harbor's firewall namespace,
   including named-network `main` and transitive service joins, and refuse `privileged: true`
   anywhere in loaded authored Compose because its host authority can change that firewall.
   Helpers in their own network namespace may retain `NET_ADMIN`; wholly public environments retain
   privileged dedicated verifiers, while cgroup and stack settings remain permitted.
   The OUTPUT rule adds defense in depth for a workload in the host network
   namespace. A privileged grader retains host authority to change the rules.
   Agent full privileges
   stay refused unless a task sets `[metadata.ge] privileged_environment = true` (2026-11-09):
   that opens boolean `privileged` or `runtime: sysbox-runc` in its own `environment/` on a
   wholly public network only; a privileged container controls this VM and its grader
   (TM-27); a Sysbox one maps container root to an unprivileged host user and sees no host devices (measured once on the Batch image, not a proof of isolation), and needs a boot image baked with `--sysbox`. `pid: host`, devices, other added capabilities, non-narrowing `security_opt`, and host paths
   outside the task directory (the Docker socket included) remain refused; the platform's
   log and artifact folders remain allowed (`compose_networks.py`). Task networking stays on bridges the
   rule filters: named networks setting only `internal`, `driver: bridge`, `attachable` or
   `labels`, attachments with `aliases`, `network_mode: none` or `service:<another service in the
   file>` (that namespace sits on the file's bridges), and `extra_hosts` naming no metadata host
   or link-local address. `name`, `external`, other drivers, `driver_opts`, `ipam`,
   `enable_ipv6` (the rule is IPv4 only), `network_mode: host`, `bridge` and `container:` stay
   refused. A local reproduction of the rule (stub metadata server in its own namespace, routed
   through FORWARD) showed every allowed form reaching it without the rule and timing out with
   it, while a host-network container still reached it.
   Live probes on 2026-09-20 (ticket 454): before, an agent-like container got a working token
   holding create, delete, get and list on the whole bucket; after, it is refused while DNS and
   internet access still work.
   Since 2026-10-26 every job first runs `HOST_CA_REFRESH`, which installs Debian's current
   `ca-certificates` and restarts dockerd before any pull: Google's image `20261016` ships
   `20250419~deb12u1`, which still trusts `emSign ECC Root CA - G3`, and dockerd sends its
   registry token over TLS. A VM booted from that image moved to `deb12u2` (G3 gone; G1, C1
   and C3 kept) in about 15 s on an e2-small. If apt fails, the task runs on with the image's
   bundle and logs `ge: the host CA refresh was skipped`.
5. **A VM token cannot delete or alter a stored run tree under `sha256/` (454)**: `infra/gcpbatch/main.tf` grants the shared
   runner identity `objectViewer` on the bucket, `objectCreator` only under `sha256/` (trees are
   uploaded with `if_generation_match=0`, never overwritten) and `objectAdmin` only under
   `jobs/`, `skill2env/generation/` and `skill2env/validation/` (the last two outlive the
   removed Skill2Env conversion, which was their only writer),
   the live scratch it does rewrite (`live/harbor.log.tail`, `live/<trial>/meta.json`,
   `done.json`). Reading is unconditional because GCS evaluates `objects.list` on the bucket, and
   `LiveRelayPush._highest_sequence` lists `jobs/<job>/<phase>/live/<trial>/batches/` to resume
   after a preemption: a prefix-conditioned viewer was probed and refused every list with 403.
   Since U9 a new job's trees go to the shared `-cas` bucket under the same create-only
   grant (`runner_cas_trees`, `sha256/` only); the worker may create its wheels there
   (`worker_cas_trees`) and read trees back (`worker_cas_read`), and `-batch` keeps `jobs/`.
   The shared runner can write across `jobs/`, read every job's objects, and read every
   in-flight job's secret, since the worker binds each one to it (TM-27). The metadata guard
   restricts ordinary task containers below host privilege; a service that controls its VM
   gets all three. Deployed IAM matched this on 2026-12-15. `test_run_bucket_access.py` fails if an unconditional runner grant can delete, if a
   conditional one is not built from the prefix table, or if any prefix outside those three
   output prefixes carries a role that can delete. The bucket declares a 90-day soft-delete window, so an object deleted
   or overwritten by anything stays recoverable.

   For a job identity canary (STA-325), Terraform grants the dedicated account
   object read, list and overwrite access at `jobs/<job_id>/`. The worker binds
   the payload to the same account and saves it on the handle for each later
   launch. Regrades use their own UUID. The shared account can still read and
   write canary folders until it is drained and its broad grants are removed,
   and jobs on it keep their secrets bound to it. No canary had been
   provisioned by 2026-12-15. ADR-0036 rollout step 1 records the step-2
   canary reserved that day, and step 3 lists the grants to remove. See
   [ADR-0036](../adrs/adr-0036-gcp-batch-job-write-isolation.md).

   For hosted team harness jobs, opt-in `team_private_asset_buckets` and
   `team_private_asset_grants` add per-job private asset reads through the get-only
   `geTeamPrivateAssetReader` role and an object- or prefix-conditioned bucket member;
   see [ADR-0036](../adrs/adr-0036-gcp-batch-job-write-isolation.md) for the contract
   and validation, `tests/team_private_assets.tftest.hcl` for grant behavior, and
   `test_run_bucket_access.py` for the static guard.

   No automatic or age-based rule deletes anything here (453) -- the one caller that deletes is
   an admin's explicit purge of a failed/cancelled run (ticket 455,
   `ge_api.services.run_purge._purge_bucket`), and it stays inside this same shape: it calls
   `NamedObjectStore.delete_prefix(f"jobs/{job_id}/")` through a `LiveRelayStore`, the mutable
   `jobs/` scratch this invariant already grants `objectAdmin` on, and it never touches
   `sha256/`. `ObjectStorage.delete` (`ports/storage.py`) removes one object by digest, but
   `_purge_bucket` never calls it, and the runner grants carry no delete role on `sha256/`, so a
   purge cannot remove a phase tree's manifest or file blobs, shared with another job's tree or not.

## Per-task source builds (GE-265)

For `[metadata.ge] image_policy = "on_demand"`, each phase builds its recipe
closure locally using an isolated BuildKit builder. The grader rebuilds any agent
image dependency from source on the grader VM; task images are neither pushed to a
registry nor transferred from the agent VM. This policy does not bake task images
into boot disks or export a persistent build cache.
A verifier role that rebuilds environment recipes builds under its own `build_timeout_sec` plus the
task environment's (`source_build_clock`). For an on-demand task, `shape.py` budgets each separate verify pass its own
clock (the task's when it has no table) plus the task clock, summed across steps; a prebuilt
task image is never rebuilt, so nothing is added. The agent phase of a two-phase job counts only the task build.

The nullable `runtime_image_policy` index is populated during ingestion/backfill.
Deploy migration `265a1b2c3d4e` before launching opted-in tasks; since 2026-09-23
`PhaseManifest.source_build_protocol = 3` reaches the VM in the job's own ge-core
wheel rather than the image. Local Docker tests establish build,
trial isolation, cancellation, timeout, and cleanup behavior; actual Terminal Bench
2 then 4 cloud runs remain separate acceptance work.

## Shared runtime Compose validation (232 follow-up)

`LocalHarborRunner` selects `GuardedDockerEnvironment` for plain Docker startup;
`PinnedDockerEnvironment` and `SourceDockerEnvironment` inherit the same guard.
It checks task-authored Compose and extra overlays before starting or building,
using the same role-aware policy as bundle import and fork; its own generated
image overlays remain outside the task-authored check. The policy applies to root
and separate step verifiers even when grading runs on the agent VM:
`network_mode` other than `none` or a sibling service, network definitions beyond
`internal`, `driver: bridge`, `attachable` and `labels`, attachment options beyond
`aliases`, includes and extensions refuse. Compose-made bridges remain allowed.
When Harbor starts the environment with its egress sidecar (any non-public policy),
a service with no `network_mode` or `networks` of its own that keeps `ports`,
`expose`, `hostname` or `extra_hosts` also refuses, because the sidecar joins it to its namespace and Docker will
not start that pair (`egress_controlled_phases` derives the phases from Harbor's
network plan for admission; the runtime passes `_enable_egress_control`). Both
apply it only to the files Harbor loads (`docker-compose.yaml` and extra overlays).
A service that sets `network_mode` may not also set `networks`, and one that joins a
sibling may not set `ports`, `expose`, `hostname` or `extra_hosts`; a `service:` chain
that loops refuses, and the chain walk reads each service once. A file whose aliases expand
past 20,000 nodes, or past 2 MiB of string characters, refuses before any per-service scan
(the largest published file holds 260 nodes and 6.7 KB). Only Compose's own value types load:
`!!binary`, `!!set`, `!!omap` and `!!pairs` values refuse, so the caps count everything the checks read. Parsing itself stops at 50,000 YAML nodes, and `<<` merges stop at 50,000 pairs: each merged map is charged at its flattened size before it is copied.
The loader extends `yaml.SafeLoader`, adding only value constructors for Compose `!reset` and `!override`; Python object and function constructors refuse.
A task may not define a service named `harbor-docker-egress-control-sidecar`: Compose would merge it into Harbor's sidecar, which holds `NET_ADMIN`.
An `extra_hosts` host must be a plain hostname (letters, digits, `.`, `_`, `-`), because Docker
writes it into `/etc/hosts` as given, line breaks included.
GCP admission, separate phase VMs, artifact handoff and credential channels are
unchanged by that change.

The private Harbor plugin root links the platform-owned `ge_core` and
`ge_cli_core` packages, the roots `source_identity.package_roots()` names
(`ge_cli_core` since 2026-12-11, STA-786), so a separately installed configured
Harbor executable can import these adapters without changing its interpreter or
dependencies. The rendered configuration
keeps canonical `environment.stream`; adapter arguments pass the pinned Harbor
factory's import-path check and restore that request in the Docker constructor.
Harbor's existing refusal of streaming with task Compose or egress control remains.
The isolated factory contract uses `GE_TEST_HARBOR_PYTHON` to select a separate
environment containing exactly Harbor's dependency closure, and skips explicitly
when that interpreter is absent. All three adapters load there and enforce the
agent/verifier Compose distinction; the pinned Harbor dependency chain already
supplies `pydantic-settings` through LiteLLM. The test adds no repository
site-packages and installs no packages itself.

The direct-runtime tests exercise prebuilt and on-demand tasks without launching
cloud VMs. They do not prove GCP BuildKit metadata isolation; the separate
source-build correction was merged through
[PR #298](https://github.com/davidbzyk/general-environments/pull/298).

## Immutable source dependencies (GE-265B)

Both phase manifests retain the same approved dependency set and task archive
identity. The grader verifies that contract and rebuilds its local source
closure; generated task OCI images are not transferred between VMs.
See [source image approval](source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

## Isolated source-build networking (GE-265A)

Protocol 3 installs source-build packet filtering before the BuildKit daemon or RUN can fetch anything. Each phase owns a proxy, namespace owner and internal Docker network; DNS answers and redirects cannot reach private/special IPv4 or IPv6 destinations. Host Docker stages only trusted bootstrap; image-only services are materialized under the same isolated builder.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or the local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. A phase can also refresh repository pull tokens through a private
expiring file owned by the trusted phase process (`source_token_channel.py`): `run_phase` in
`gcp_batch/runner.py` opens a `SourceTokenChannel` when it is given a
`source_build_token_source`, but the shipped phase entry point passes none, so no deployed lane
opens it today.
Only approved dependencies at the bootstrap registry origin enable this channel.
Every recipe/import validates its host and expiry before copying the token into
the private Docker config. Renewal failure cancels Harbor and fails the phase;
all exit paths remove the file outside uploaded artifacts. Shared, scratch and
public-only tasks create no channel. Local authentication remains unchanged.

## Runner image and per-job code (2026-09-23)

The separate runner publisher uses the `ge-runner-images` Temporal queue. Its
controller authorizes the source and repository, bundles GE and Harbor Git
objects, and runs the recipe on a fresh Cloud Build worker using a configured
immutable toolchain image. The controller inspects the pushed digest before
signing its receipt; catalog workers hold neither private authority. The
publisher allows one globally active build with a 25-minute execution ceiling;
daily build-count and reserved-runtime limits are opt-in, shared across datasets
using the same runner image repository. Compatible signed images are reused.
The signer, admission keys and restricted IAM require the setup in
[runner publications](../../infra/beast/runner-publications.md). Worker adoption
and automatic launch preparation are enabled by later stack layers.

Cloud Build state changes reach the existing signer through a host-specific topic
and durable Pub/Sub subscription. Hints for registered owners are acknowledged
without GCS sidecars; the generation-fenced submission intent remains the adoption
authority. Provider GETs verify results after registration, notifications and
reconnects. The existing
300-second estate reconcile publishes lower-trust hints on the separate
`ge-runner-build-recovery` topic. The worker cannot publish provider events.
The signer coalesces provider and recovery hints independently into at most one
active-owner wake per 300 seconds each and never stores their payloads. The signer
gains no database access. See the producer-first rollout and outage budget in
[the worker runbook](../runbooks/worker-loop.md).

Every phase's Batch job runs the toolchain image's bootstrap, which installs the
launching worker's ge-core wheels from the shared CAS bucket (`-cas`, U9) before
`ge_core.gcp_batch.runner` starts. Alongside the pinned Harbor fork wheels and locked ge-core requirements (including `docker==7.1.0`), `images/batch-runner/Dockerfile` stages source checkouts of pinned `bespokelabs-sandbox` (`/opt/ge/bespokelabs-sandbox`, no wheel build) and `multi-agent-harness` (`/opt/ge/multi-agent-harness`, `harness/` subdir) on `sys.path` via `ge-team-toolchain.pth`, and its `gcpbatch` target (not the shared `toolchain` stage, so `catalogsync` never inherits it) bakes the hub runtime archive (`/opt/ge/hub-runtime.tar`, carrying SHA-256-verified `uv 0.11.28`, managed Python 3.12, and the `hub-constraints.txt` venv) for team runs. `_create` ships them (`_code_env`) and puts
`GE_CODE_STORE`/`GE_CODE_WHEELS` in the job's plain environment beside
`GE_RUNNER_IMAGE`. `_runner_image` refuses, at submit and at every phase, an image
whose toolchain contract differs or that has none (`runner_image_stale`). The shared
`provider_reason` refuses a readable OCI Entrypoint unless it exactly matches
`expected_entrypoint("gcpbatch")` (`runner_image_wrong_provider`):
`["python", "/opt/ge/runner_bootstrap.py", "ge_core.gcp_batch.runner"]`.
Ordinary provider checks tolerate registry metadata read failures; fresh preparation holds
on transport faults and requests repair for a missing manifest. The
legacy manifest-schema label check (187) and its old rebuild queue are gone;
current toolchain preparation uses Temporal as described below. On 2026-09-30 an
`awsbatch` build pushed as `batch-runner:main` ran 15 graders into argparse exit 2;
`build_batch_runner_image.py` now publishes each provider under its own repository
(`PROVIDER_REPOSITORIES`: `gcpbatch` and `catalogsync` since the AWS lane's retirement). A deployed
image supplies the wheels from `GE_RUNNER__CODE_WHEELS_DIR` (checked against its
`manifest.json` digests) instead of a checkout. See
[runner code per job](../runbooks/worker-loop.md#runner-code-ships-per-job-2026-09-23). The `ge`
repository's cleanup policy (2026-10-02, `infra/gcpbatch/main.tf`) deletes untagged
`batch-runner` builds older than 30 days and keeps the ten newest, so any tag a deployment
names stays. `catalog-sync` (pinned by digest in `infra/litellm/gcp`) is never matched. The
cleaned packages live once, in `ge_core/registry_cleanup.json`: Terraform reads it with `file()`
and `images.record_image`, the one writer of `environment_images` (publish, push script and
corpus ingestion alike), refuses a task image under `batch-runner*` in the one repository the
policy covers, this estate's own (`GE_GCPBATCH__REGISTRY_HOST`, `GE_GCPBATCH__PROJECT` and the
JSON's `repository`, which Terraform's `repository_id` reads too; `images.cleaned_repository`,
`ImagePathReserved`); another registry's or project's names stay free. The resolver sends the
worker's token only to Artifact Registry hosts (`*-docker.pkg.dev`), and a `:tag@sha256:` pin
is read by its repository path alone. A digest pin that is not the job's stored runner image is still
HEADed uncached (`RegistryImageResolver.confirm`): a 404 is refused by name, naming the setting to
repoint (the egress sidecar image), and any other fault fails open like a tag lookup.
Since 2026-11-21 the resolver holds nothing between lookups (Code rule 13): every tag lookup
HEADs the registry and every `metadata_for` call fetches the manifest and config again, returning
the labels and the Entrypoint from that one config. A prepared launch takes its runner digest from
its stored `preparation_builds` row and makes no registry call (2026-11-30); a deleted image fails
when Batch pulls it, and the verdict stays. Probe, build, and a missing binding still read the
registry. Harness and dataset images have no stored binding, so they stay on the registry.
Adopting a signed `toolchain-*` replacement reads its config once:
`compatible_publication` returns the digest with the `ImageMetadata` it matched, and the provenance
check (`_check_source_commit`) reuses it. During a registry outage the runner now refuses a launch whose egress
sidecar is a tag (`egress sidecar image … did not resolve to a digest`), where the old
five-minute tag map answered from memory. A sidecar pinned by digest still fails open on a
transport fault, and an unreadable label or entrypoint leaves the image unchecked on an ordinary
launch.
A queued job's digest was `:main` at launch, so only ten rebuilds within its placement
budget could age it out; the KEEP rule's note in `main.tf` records why that cannot happen.

The 18 scoped provenance and sidecar decision tests in `test_gcp_batch_runner.py`
use fixed synthetic runner-contract ingredients and digest, with registry answers
keyed by reference. They retain the submit/phase and refusal assertions, including
the git probe's thread dispatch. The real checkout recipe scan remains exercised
by `test_runner_contract.py::test_the_digest_is_the_harbor_pin_the_lock_and_the_bootstrap`.

## Live publication from the agent VM (414)

`test_gcp_batch_runner_live.py` now uses a receipt-driven fake Harbor runner and event-backed filesystem observers rather than launching a subprocess. The tests retain the real phase and live publication logic, checking the scrubbed named objects and unsealed phase tree, grader silence, worker join and final relay/cleanup order on errors and cancellation. The mocked tests do not establish subprocess or native watcher behavior.

The agent-phase VM no longer waits silently for Harbor to exit. `run_phase`
starts `VmLivePublication` (`ge_core.live.vm`) beside the Harbor process. It
subscribes before its startup scan, then Linux inotify or macOS FSEvents wake
`TrialWatcher` for output and Harbor log changes. Existing ancestors cover output
created later; parent subscriptions cover atomic replacement and file content.
Generated `.ge-live` writes are excluded, so idle phases cause no timed scans.
A source event starts a one-second one-shot window to coalesce writes; phase stop
bypasses that window and joins the active watcher before the final flush.
Each publication writes every trial's `.ge-live/` as the worker does (from the log that the task
names with `live_log`, when it names one: [ADR-0097](../adrs/adr-0097-a-task-names-its-live-log.md);
a Harbor config whose `agent.name` is omitted or `null` with a structurally valid `module:Class`
`agent.import_path` is accepted by `TrialWatcher` when the absolute `task.path` declares
`live_log`, publishing it with `agent_name="unknown"` without importing or broadcasting
`import_path`), then
`LiveRelayPush` mirrors what changed to `jobs/<job>/agent/live/` in the named
object store: one object per durable step batch, `meta.json` on change and a
bounded `harbor.log.tail`. Both `LiveRelayPush` and `LiveRelayReader` also accept
an explicit `prefix`, and `VmLivePublication` accepts an optional caller-owned
`changed` event and `create_only=True`: plugin runs (`plugin_exec._run_role`) use
that path at `plugin-runs/<analysis_id>/live/` (`plugin_live_prefix`), writing
append-only batches and one-shot `meta.json` (skipping overwriteable `trials.json`,
since `LiveRelayReader.trials()` falls back to listing, and `restart.json`, since
plugin runs use `max_retries = 0`) to stay within `roles/storage.objectCreator`. The first pushed batch opens on the task instruction
(`test_the_agent_vm_pushes_a_stream_that_opens_on_the_task_instruction`; the rule
lives in the publisher, see the worker-loop runbook). Only failed publication
attempts, including transient discovery and relay reads, schedule a retry using the
legacy interval argument; missing startup files are normal and phase exit still
flushes final output (`test_a_failing_tick_does_not_end_the_publication_loop`).
The watcher processes every trial before reporting a local publication failure to
the VM. Successful trials reach the relay on that tick; the failed trial retries
without another source write. Other watcher callers retain isolated-failure results.
The relay seeks to its saved byte offset in `.ge-live/steps.jsonl` under a shared lock.
It advances past complete lines and starts at zero if the file is shorter than the offset.
The native log readers can also resume from an explicit cursor in a Harbor step archive.
A Codex reader asked to finalize a turn waits until it has read through the end of the file.
When a newer Codex rollout file appears while the previously tailed rollout still has unread
bytes at the same `(device, inode)`, `CodexNativeTailer` drains the previous rollout first
with `flush_pending=True` (flushing complete pending turns while leaving unterminated partial
EOF bytes buffered, and falling through to the newer file if no progress is made) and marks
unread input so the next poll switches cleanly. Across rollout switches, file rotations, and
durable restarts, both `CodexNativeTailer` and `RawTextNativeTailer` carry prior token and cost
baselines via `restore_totals` or restore exact same-file session-accumulator state from local
`.ge-live/usage-state.json` (`live_trajectory.read_usage_state`, written by `LiveTrialPublisher`
beside each batch and removed on terminal seal; never uploaded by `LiveRelayPush`).

Each wake drains the current bounded transcript input before waiting again; a fully
read unfinished turn waits for new input rather than repeating projection work.
An empty exhausted agent source receives one follow-up to select verifier output;
an empty verifier then waits for its next native change. When verifier output exists
but the agent tail still holds read lines (a usage waiting for its call, a turn
with an unanswered call, or a single-step Codex pending turn), that follow-up first folds them into steps as the stored fold
does, and the poll after it selects verifier output. Phase exit folds them the same
way with no verifier output: `finish` ticks once more with `final=True`, so held lines
reach steps before the last push the API builds the final document from. Both folds also
take a last record with no end yet as it stands, as the stored fold does, once every byte
of the file is read, less a character the end of the file cuts short (the stored fold
refuses such a log; see [the worker loop](../runbooks/worker-loop.md)).
A tick before phase exit holds a prose line cut inside a character until the agent's next
write and publishes what it would without that line, as the worker loop does.
Native subscriptions retry a disappearing parent against its surviving ancestor.
Unsupported or failed native subscriptions log that live publication is unavailable
and cannot fail a completed Harbor phase; the final snapshot remains authoritative.
The pinned `watchfiles==1.2.0` private `RustNotify` guard accepts only `Recommended`
and immediately closes any fallback ([fallback source](https://github.com/samuelcolvin/watchfiles/blob/v1.2.0/src/lib.rs#L205-L225),
[backend representation](https://github.com/samuelcolvin/watchfiles/blob/v1.2.0/src/lib.rs#L330-L332)). The
scrubber comes from the VM's own secret payload (`scrub_materials(spec)`, including
seat and judge credentials, signed proxy tokens, virtual keys, task secrets
and nested tokens that meet the scrubber's length and variety thresholds) and from
`login_texts`, the other texts a start.sh run's `.env` can hold a login in.
Raw agent and verifier output keeps possible credential prefixes behind the
committed cursor until the next write or final drain. The API builds the final
document when the stream closes. The grader phase publishes nothing.
Since 2026-09-23 the live modules reach the VM in the
ge-core wheel the worker ships with the job, and since STA-1137 the projectors reach
it in the standardenvs-core wheel shipped beside it, so a VM publishes with the
launching worker's own live code. The native watcher dependency is in the
runner image's frozen ge-core requirements; its first adoption requires that
rebuilt image, while later code-only changes still travel in per-job wheels.

Nothing on the worker sits between that prefix and the browser (ticket 445). The
API opens the same named store (`job_logs.phase_named_store`, behind the estate
check every bucket read shares) and `LiveRelayReader` turns the pushed batches
into the stream route's `step` events, lists a job's live trials, and reads the
`harbor.log.tail` the job-log route serves while the VM runs. The VM pushes that
tail already scrubbed, with any line cut by the tail window or still being
written dropped. One read does a bounded amount of work whatever the VM pushed:
`MAX_BATCHES_PER_READ` batches listed past the caller's sequence cursor,
`MAX_READ_BYTES` of batch data, a `MAX_DISCOVERY_NAMES` listing when the trial
index is missing, and a tail read capped at `LOG_TAIL_BYTES + 1` so an oversized
object is never downloaded. A read stops at the first unreadable batch and names
it (`stalled_at`), which the stream route reports as a `degraded` state so a wedged
preview is never mistaken for a quiet one; the final document still arrives. A
batch that starts again at step 1 (a Spot retry reran the phase) drops what the
read had collected, so one read never splices two executions
(`test_reader_never_splices_a_retried_vms_stream_onto_the_first`). A viewer that
was already watching has a cursor from the execution that died, and the client
ends a stream on any step id at or below its cursor, so re-sending steps alone
would break it. Since ticket 448 the reader sets `restarted` when a step-1 batch
arrives after it has already seen steps (or a nonzero sequence) and returns the
retry from its own step 1; the SSE loop then emits `reset`
(`{"reason": "execution_restarted"}`) and sets its cursor to 0 before the steps,
and the web client clears its preview steps and cursor on `reset`. A viewer that
reconnects with `Last-Event-ID` re-walks the bucket from sequence 0, meets the
restart batch again and gets the same `reset`, so an old cursor is never
resurrected. The web and the API ship together; a client from before the event
would treat `reset` as a protocol error. Ticket 450: a replacement VM's push can
die before it ever writes a step-1 batch of its own. On its first sync, a fresh
`LiveRelayPush` that finds the store already past sequence 0 for a trial it has
no local offset for writes one boundary object first (`LiveStepBatch` with no
steps and `restart: true`), and `LiveRelayReader.steps` treats that object
exactly like a step-1 batch, so a viewer past the dead execution's steps -- new
or returning -- still gets `reset` and an empty preview instead of the dead
execution's (`test_a_dead_retry_resets_a_mid_stream_viewer_to_an_empty_preview`,
`test_a_new_viewer_of_a_dead_retry_gets_no_old_steps`). The boundary write is
gated on `_highest_sequence(name) > 0` on that first sync only, so a healthy
single execution's own first batch never triggers it, and a batch landing ahead
of its `meta.json` (the routine write order above) is never mistaken for one
(`test_a_healthy_stream_never_resets_though_meta_lags_its_batch`). The boundary object is named `NNNNNNNN.restart.jsonl`: a reader from before 450 matches plain batch names only, so it skips the boundary instead of stalling on it, and an ordinary batch is serialised without the `restart` key (414's skew rule). The push first writes the trial's `restart.json` pointer naming the newest boundary's sequence, then the boundary object, so a VM dying between the two leaves the pointer; a reader that finds the pointer but no object still resets a returning viewer. A read lists at most `MAX_BATCHES_PER_READ` objects, so after a full page the reader reads that one pointer (`_latest_boundary`) and starts at the boundary, and a long dead execution's pages are never served first, whatever the listing caps. The docker lane has no such event: a
worker retry there is a new job with a new trial directory
(`test_a_viewer_already_past_the_retrys_steps_is_told_to_start_over`,
`test_a_viewer_past_a_retried_vms_steps_is_reset_and_shown_the_retry`, deleted in STA-107). Because the VM
never seals, the stream's final document is the trial's slice of the shipped
tree, scrubbed by the API with the job's captured credentials
(`trial_stream.relay_final_trajectory`); the database supplies the trial id and
the terminal state. The worker's `LiveRelayPull`, its rotation cursor and
`stash_live_state` are deleted, and with them the refusal that failed six
succeeded runs on 2026-09-18 (`unexpected files under <tree>`).

Since SN-U11 (2026-10-01) the worker holds no phase tree. `GcpBatchRunner.phase_tree(handle)`
returns a path inside a `batch_evidence.PhaseTree`, one `ManifestTree` over the agent and grader
manifests the handle names (`<job_id>/agent/...`, `<job_id>/grader/...`, plus
`<job_id>/handle.json`), reading each phase manifest under `MAX_PHASE_MANIFEST_BYTES` (32 MiB;
2026-12-03 Codex review measured ~600 MiB RSS decoding a 29 MB manifest whole) and indexing every
shipped entry without an artifact-size slice. Its files are `task_tree.LazyFiles`, fetched
through the verifying reader only when a parser reads one, so unopened trial outputs (such as a
1.4 GB `apex_final.tar.gz`) stay in the bucket and are never transferred while large
`artifacts/manifest.json` files up to `MAX_INGEST_JSON_BYTES` stay readable
(`test_phase_tree_keeps_large_artifact_manifest_and_skips_outputs`). Batch ingest imposes no
global per-file read cap on streamed reads; files that fit are held in an LRU of
`INGEST_KEEP_BYTES`. Ingest readers of `artifacts/manifest.json` (`collection_failed` and split
grading's manifest equality) share `MAX_INGEST_JSON_BYTES` (64 MiB; dated to the 2026-10-14
2.2 GiB peak RSS whole-read measurement in `live_trajectory.py`, shared with the trajectory
bound): manifests over 64 MiB are refused without downloading the blob and treated as failed
collection or source-trial mismatch
(`test_collection_failed_refuses_artifact_manifest_over_64_mib`,
`test_split_grading_refuses_artifact_manifest_over_64_mib`). A stored object
whose bytes do not match its digest raises `StoredTreeCorrupt` and aborts the ingest
(`test_a_corrupt_stored_file_aborts_ingest_rather_than_reading_as_missing`). `attested_tree`
on a stored phase is true when the digest the VM reported names that manifest, and a manifest
the handle does not name is refused (`test_a_shipped_tree_is_attested_without_fetching_large_outputs`,
`test_a_manifest_the_handle_does_not_name_is_refused`); the receipt and slice rules for an
extracted tree are deleted with the trees. `collect` reads `result.json` from the same tree,
and raises `FileNotFoundError` while the handle names no grader output. The replica that
claims the row reads the handle from its `runner_handles` row (SN-U10), else from the durable
`external_ref` column, as `status` and `cancel` do
(`test_collect_on_another_worker_recovers_from_the_durable_handle`). `batch_scratch`,
`_materialise`, `discard_output` and every output-directory `mkdir` are deleted, so a finished
job leaves nothing on the worker (`test_a_finished_job_keeps_nothing_on_the_worker`). The
bucket is the record and the worker keeps no copy of it. The console is the last 414 layer.

## Runner state is a row (SN-U10)

The handle `GcpBatchRunner` writes before every provider call lives in
`runner_handles` (`ge_core.ports.runner_state.HandleStore`, implemented by
`ge_api.services.runner_handles.PostgresHandleStore`), one row per job, saved in its own
short transaction while the worker holds the job row. The table has no foreign key
because an FK check would have waited on that lock. The lock was `FOR UPDATE` until
#1227 made it `FOR NO KEY UPDATE`. That second connection is why
`ge_worker.main.database_settings` lets the pool overflow to two per running VM
(`test_every_running_vms_poll_gets_its_handle_connection`, deleted in STA-107). Any replica rehydrates a job from that row
(`test_a_replica_adopts_a_submit_that_crashed_before_the_worker_committed`), and the
per-phase payload `provider_metadata` reports is derived from the handle, so no
`batch-phases.json` is kept. The row is the only handle: the one-time read of a
`handle.json` a pre-SN-U10 worker left on the VM disk was removed on 2026-10-05, after
deploys had run it and with no unfinished Batch job in the database
(`test_a_handle_file_on_the_worker_disk_is_never_read`). `load_phase_tree` places
the row's handle at the tree's `<job_id>/handle.json`, which `batch_evidence.batch_job_dir`
recognises a batch tree by (`test_ingest_recognises_the_tree_the_runner_itself_materialised`);
nothing is written to the worker's disk.

Every phase's Batch job and VMs carry the labels `ge-user` (the submitter's `User.user_id`) and
`ge-organization` (the job's billing `Organization.organization_id`, STA-65) when each id matches
`[a-z0-9_-]{1,63}` (a sign-in or organization UUID always does; any other id, even one
Google's label rule would accept, gets no label)
(#1796, `compute-usage-metering.md`). The handle stores `submitted_by` and `organization_id` at
submit, for a new job and a regrade alike, so a grader phase or retry built from the row carries
the same labels (`test_every_phase_of_a_trial_is_launched_for_its_submitter`,
`test_a_regrade_is_launched_for_its_submitter`). Both fields are optional, so the handle schema
version stays 9; a handle saved before them has neither, and its later phases run unlabelled.

The runner also reports to the compute usage books through the record-only
`RunnerLaunchMetering` port: each phase attempt before `_create_job`, and from
`_write_handle` each currently running phase (`_phase_starts` -> `started`,
idempotent so transient DB errors or pre-migration running handles recover)
and each phase the new handle shows succeeded or replaced (`_phase_endings` -> `ended`).
A failed record is logged and never stops the launch (`compute-usage-metering.md`).

## The batch bucket is the record (453)

**Since U9 (2026-10-02) the record is wherever the handle says.** `GcpBatchHandle.trees`
(handle schema 3, so a v2 worker refuses such a handle rather than drop the field)
records the shared CAS location at a job's first launch, and both phase manifests carry it
as `tree_cas`, so the VM writes its tree there and ingest reads its manifests from there
(`GcpBatchRunner.phase_tree`, through `_tree_store`).
`tree_location` is the one rule the runner and `job_logs.phase_storage` share:
- the recorded `trees` wins (a worker whose CAS is another bucket refuses the job);
- a pre-U9 handle (`trees` is None) reads the shared CAS, where its trees were copied;
- with neither, it raises; no path reads trees from `-batch`.

The VM runner refuses a manifest without `tree_cas`, and a regrade's source tree is read from
the CAS like any other. #710 (2026-10-17) matched all 66,077 objects under `-batch/sha256/`
against the CAS by name, size and CRC32C, deleted them, and removed the
`legacy_trees_migrated` switch, the `batch_cas` client and the batch-first probes; the content
sweep no longer walks `-batch`. Soft delete keeps the deleted originals for 90 days. The `-cas` bucket has
versioning on and no lifecycle rule (read live 2026-10-02), so a deleted or overwritten tree
stays restorable as a noncurrent version: 454's protection with no 90-day limit. Migration,
run once no non-terminal pre-U9 handle remains:
`gcloud storage cp -n -r gs://<project>-batch/sha256 gs://<project>-cas/`. The objects are
digest-named, so the copy was idempotent. It deleted nothing; #710 did that afterwards.

Before U9:

Since 449 the shipped tree in the bucket is the only copy of a finished run's folder, and
since SN-U11 the worker never extracts one. `infra/gcpbatch/main.tf` therefore gives the bucket
no lifecycle rule: the 14-day delete it carried from ticket 121, when the worker's disk was
the record, removed 1,052 objects of 5 to 6 Sep runs on 2026-09-20 before it was cleared.
`test_run_bucket_retention.py` fails if the lane's Terraform gives the run bucket a rule
that deletes objects.

## Hosted deployments launch only on this lane (2026-09-25)

`RunnerSettings.allowed_lanes` (`GE_RUNNER__ALLOWED_LANES`, unset means every lane) names the lanes a deployment launches trials on; the hosted VM sets `["gcpbatch"]`. `RunnerSettings.lane_refusal` returns the reason every refusal uses. `POST /jobs` refuses after `resolve_sandbox` picks the lane. `POST /run-groups` refuses before any lane probe. `lane_readiness` reports the lane not ready with the same reason, so the launch form shows it.

The same retries, and run-group operator retries, ask `lane_refusal` about the lane they clone, and the Temporal dispatcher's start pass leaves a row on a lane the allowlist leaves out unowned (and Studio admission never claims it), so a docker job queued by any path never runs on a gcpbatch-only VM.

## GPU tasks (2026-10-02)

A task whose `[environment]` declares `gpus > 0` runs its agent phase on a GPU VM; the grader phase gets a GPU only when Harbor's effective verifier environment (`resolve_effective_verifier_env_config`) declares one, so worldauditbench-threejs grades on the CPU type. Since 2026-11-01 each CPU phase of a GPU job is sized as in a CPU job (`_with_derived` reads the phases in `gpu_shapes`): that grader gets its own type and measured limits, and all 21 GPU jobs to that date put the GPU on the agent alone. Admission (`sandbox._task_gpus`) records each phase's count and types as a `job_sandbox_gpus` row, which `JobSubmission.environment_kwargs` hands back as `gpus`; retries copy the rows. `gpus` is a per-task kwarg on the gcpbatch lane row (2026-10-12), so one run group launches GPU and CPU tasks together, each child on its own VM shape, instead of refusing them as different execution plans.

`gcp_batch/gpus.py` holds one registry row per GPU type, cheapest first: T4 is an `n1-standard-N` with an attached `nvidia-tesla-t4` (an `accelerators` block), L4 is a `g2-standard-N` that implies it, A100 (40GB) is an `a2-highgpu-Ng` (`1g`/`2g`/`4g`/`8g` for 1/2/4/8 GPUs, 12 vCPUs and 85 GiB each) that implies it, sold only in `us-central1-a`/`-b`/`-c`/`-f`, `us-east1-b`, `us-west1-b`, `us-west3-b` and `us-west4-b`, and A100-80GB is an `a2-ultragpu-Ng` (same counts, 12 vCPUs and 170 GiB each) that implies it, sold only in `us-central1-a`, `us-central1-c`, `us-east4-c`, `us-east5-a` and `us-east5-b`. 16 A100s take `a2-megagpu-16g` (96 vCPUs and 1360 GiB), which only `us-central1-a`/`-b`/`-c`/`-f` sell: an offering's `type_zones` gives a machine type sold in fewer zones than its row its own list, and `zones_for` reads that list for the type. A2 names count GPUs, not vCPUs, so `gpus._NAMED_SIZES` holds each registered A2 type's GPU count, vCPUs and MiB; the A100 and A100-80GB rows take their machine types from it, and `builtin_vcpus` and `builtin_memory_mib` read it. A GPU shape is the machine-type string placement already keys on, with an attached accelerator spelled `n1-standard-4+nvidia-tesla-t4:1`; `machine_of` and `gpu_of` read it back. `placement.phase_shapes` maps the task's `gpu_types` in its own order (none: `DEFAULT_GPU_TYPES`, T4 then L4, so a task gets an A100 only by naming one), sized to the smallest machine with the job's CPU type's vCPUs (`n2-standard-4` gives `n1-standard-4`, `g2-standard-4`, `a2-highgpu-1g` or `a2-ultragpu-1g`); a task that asks for fewer vCPUs than that A2 type still takes it. The task's `cpus` and `memory_mb` size no GPU phase: the runner's `phase_need` gives a GPU phase an empty `LaunchNeed`, so a GPU VM's memory is whatever its type carries. A run group's decided GPU host (a `machine_type` equal to its `placement_machine_type`) sizes no phase: each phase sizes from the configured CPU type, and the host leads only the phases it can hold, so a 1-GPU grader beside a 2-GPU A2 agent takes the 1-GPU A2 instead of being refused for needing 24 vCPUs. Unregistered types are skipped and a request no row can hold is refused at submit. `phase_placement` narrows zones to what a restricted shape sells and keeps every candidate's declared index; a region that sells none stays at that index and is not eligible, and when none sell the fallback raises `PlacementConfigError`. The runner's `_placement_settings` applies that same narrowing. With no capacity client, `_eligible` still skips a candidate that does not sell the shape. The runner calls `_limit_zones` and `_region_sells` in this package. `phase_placement` stays the public entry. A region-level candidate (no zones listed) in a region that sells the shape takes that offering's zones. The handle stores `gpu_shapes` per phase, and a GPU phase places with `GcpBatchSettings.for_shapes`, so it never tries the estate's CPU types; `_create` also refuses a GPU phase on any other shape (`gpu_shape_mismatch`, not retryable), and a reservation recovered by `find()` gets its accelerator spelled back on.

Quota: the regional `NVIDIA_T4_GPUS` / `NVIDIA_L4_GPUS` / `NVIDIA_A100_GPUS` / `NVIDIA_A100_80GB_GPUS` row (`PREEMPTIBLE_*` on Spot) and the project-wide `GPUS_ALL_REGIONS` bind a GPU shape alongside instances and disk; an absent regional GPU row counts as zero, and G2 and A2 draw no CPU row (`QUOTA_METRIC_BY_FAMILY["g2"]` and `["a2"]` are None). The capacity client's offer check also asks the zone for the accelerator. With nothing eligible the phase fails promptly and retryably with `placement: no_capacity (<metric>) for T4/L4 GPUs in the allowed zones` (an A100 or A100-80GB phase names its type). On 2026-10-02 the project's `GPUS_ALL_REGIONS` limit is 0 while each US region allows one T4 and one L4, so no GPU VM can start until that quota is raised. On 2026-11-25 at about 18:10 UTC, A100-80GB is granted 4 on-demand and 4 preemptible in `us-central1` and `us-east4`. Raises to 8 are pending. `us-east5` is granted 0. On 2026-11-25 `us-central1` grants `NVIDIA_A100_GPUS` 16 on-demand and 64 preemptible.

A GPU registry refusal and a capacity refusal have different fixes. `gpu_shapes` refuses at submit with `no registered GCP GPU offers <count> x <types> with <vCPUs> vCPUs; registered: <rows>` when none of the task's GPU types (T4 then L4 when it names none) has a `GPU_OFFERINGS` row with a machine for that GPU count and at least those vCPUs. The refusal comes before any quota is read. Its vCPU figure is the vCPUs of the type the phase sizes from (`placement.phase_shapes`), never the task's `cpus`: the launch's `machine_type`, which the worker also sets to a run group's decided CPU host (`_with_placement_candidate`), else the estate's type (4 for `n2-standard-4`). With the estate's type, the refusal is a code gap in `gpus.py`, fixed with a registry row or machine type. With a type that has more vCPUs than every registered machine for that count (16 against the 12-vCPU `a2-ultragpu-1g`), the registry can be complete and that type is the cause. Quota and stock refusals come later, from the runner: `placement: no_capacity` and the `capacity_unavailable` reasons, which [run-group placement waves](../runbooks/worker-loop.md#run-group-placement-waves-ticket-180) explains. Only these are quota or stock questions. On 2026-11-25 a campaign whose trials each ask for one A100-80GB was refused with `1 x A100-80GB with 4 vCPUs; registered: T4/L4` while the project held `NVIDIA_A100_80GB_GPUS` quota (above). The registry had no A100-80GB row until #2784 added `a2-ultragpu-1g` through `8g`, so each of those trials now takes one `a2-ultragpu-1g`: one GPU with 80 GB of GPU memory, 12 vCPUs and 170 GiB. `a2-megagpu-16g` serves only a task that declares 16 A100s. No quota request, IAM change or new project was needed.

The Batch job sets `install_gpu_drivers`, and a host script runs after the CA refresh and before the metadata guard: it exports a `PATH` first (Batch gives scripts none, and `nvidia-container-cli` fails without one), then `nvidia-smi -L`, NVIDIA Container Toolkit `1.20.0-1` from NVIDIA's apt repo when absent (its signing key checked against a pinned SHA-256 first), `nvidia-ctk runtime configure --runtime=docker`, a dockerd restart, and a check that dockerd lists the `nvidia` runtime. Harbor wires the device into task containers: the pinned fork (`056edc7f`, carrying #637 since `2b214569`) declares GPUs only when dockerd lists the `nvidia` runtime, reserves them for `main`, and shares them with a compose service labelled `harbor.gpu`. On a VM without that runtime Harbor refuses a GPU task instead of running it on CPU.

## Verified runner adoption

## Runner preparation (2026-10-01)

Before submitting either phase, the worker can prepare a provider-specific runner toolchain through Temporal. `GcpBatchRunner` selects a compatible configured digest or a signed replacement from the configured repository without editing the configured image reference. Per-job wheels still supply execution code; agent/grader VM isolation and retained-output grading remain in the phase protocol.

Fresh launch probes verify availability of the selected tag or digest and any
replacement publication without registry caches. Missing resolver, fresh digest resolution, labels or
entrypoint inspection capability keeps preparation held. Each placement pass captures its
fresh immutable digest and passes it to Batch creation, even if the tag moves during
placement or another job probes a repointed tag. New preparations still read
the configured reference. Automatic replacement adoption requires
an Ed25519 signed v2 receipt verified against a public key outside Temporal;
namespace access alone cannot mint provenance. The build worker alone holds the
private key, and workflow identities include its public fingerprint.
See [signing setup](../../infra/beast/runner-publications.md).

When publication verification is configured, mutable runner tags and retained digests differing from the configured immutable pin require the existing signed receipt before acceptance. Exact-digest inspection retains that verifier and cannot substitute a different publication. An explicitly configured immutable pin remains operator authority. An unsigned tag can recover a trusted compatible publication or enter automatic preparation through `runner_image_unverified`.

A preparation wait releases both a recorded reservation retained for a cancelled quota retry and an unrecorded deterministic reservation recovered after a crash between reserve and create. After releasing a retained hold, it clears the skip-quota and old capacity-acquired state so resume acquires a new reservation. A timed-out recorded release stays durable and is retried before new placement; unresolved cleanup retains reservation accounting and creates no replacement. An unavailable reservation client also retains the recorded hold and its placement grant, even after `reserve_first` is disabled; preparation resume performs no allocation quota probes while cleanup is unresolved. Cancellation keeps the named hold for a later cleanup attempt when the client is restored. Accepted intended jobs are adopted before cleanup, and confirmed deletion clears old grant metadata before capacity is reacquired. The worker durably reacquires a shared VM slot before an idle phase resumes; the adapter carries that marker through placement copies and clears it on another no-allocation image or confirmed quota wait. Accepted intended jobs still bypass preparation and retain their live reservation.

Ordinary non-quota advances persist the cancelled phase's recorded reservation until deletion is confirmed, then place or adopt the target. An unavailable client, timed-out delete or missing zone keeps the target pending without a preparation pause or placement-clock credit, including when reserve-first is disabled. Cancellation and the original placement deadline still settle the job and retain any unconfirmed named hold for later cleanup.

If admission or the owner checkpoint rejects a replacement before create intent is
recorded, the create path releases its new reservation through the provider operation
used by terminal cleanup. The cancelled phase's record can still name the old Batch job.
The release finishes before task cancellation propagates. An unconfirmed release is
logged while the original refusal or cancellation settles, and reconciliation can release
the reservation once the worker no longer owns the job.
After the owner checkpoint, the create path checks the placement deadline before
recording intent. When the budget is spent, the placement-expiry path releases the
replacement hold.

A queued agent or grader with an unused reservation releases it during a quota wait. The runner records an advance intent before requesting Batch cancellation. When Batch reports RUNNING, the job keeps its reservation and the runner waits for the outcome of the request. Success and failure settle normally unless a budget expiry was already recorded. A recorded expiry still settles as a retryable capacity failure. If the runner's quota-release request ends the attempt as CANCELLED before expiry, the runner releases the reservation and resumes placement. Once Compute confirms deletion, the waiting phase keeps its quota deadline but holds no Batch job, reservation or VM slot. It waits even when different quotas block different candidates. Existing sibling wakes and held-head recovery check eligibility and take a fresh reservation for the next attempt. A same-candidate quota-check retry can still use the bypass label. Recovery can adopt an older retry that was already created against its prior hold.

A group Pause parks an unstarted agent phase. The worker reads the stored group flag before
reserving capacity, before creating a Batch job, and before refusing a final no-capacity
pass. If a Batch job is still queued and its
reservation is unused, the runner saves a pause cancellation intent before asking Batch
to stop it. It confirms the job is gone or CANCELLED, then confirms reservation deletion
before clearing the attempt. Pause checks for the attempt's exact unrecorded reservation
even when the replacement worker has reserve-first disabled. When the handle names a
Batch job, Pause checks both its exact reservation name and the next attempt's name.
If the predecessor's delete times out and Resume arrives before the park is saved, the
reserve-first move releases the stopped predecessor's exact unrecorded hold before
reusing or acquiring the next attempt's hold.
An in-use reservation stays with the VM. A RUNNING observation prevents further pause
cancellation requests and the agent can finish and grade.
Batch cancellation has no state precondition. If a cancel sent for an idle job lands after
RUNNING, it ends only that Batch attempt. The worker records no trial failure or retry-budget
charge and keeps the same job for Resume. A parked trial has no placement deadline and
holds no worker VM slot. Resume keeps the placement and quota time remaining at the
committed group Pause. After releasing a reservation, a trial stays in **acquiring capacity**
while regional or project quota blocks Resume and reacquires a reservation for the same
job when quota returns.

Explicit Cancel on a run group outside a campaign stops an unstarted separate grader,
including one waiting for capacity, and retains the agent output already saved.
Campaigns and benchmark deletion let started trials finish grading. The existing
dispatcher wake delivers the committed group control. The runner checks group Cancel after the usage
write and immediately before creating the grader. It adopts a grader whose create may have
succeeded and checks its Batch state and reservation use before sending a cancel.
Group Cancel leaves a grader running once Batch reports RUNNING or Compute confirms
reservation use. A cancel already sent may still land after the grader starts.
The runner records the exact job before sending, waits on Batch status events, and
releases the hold after Batch confirms shutdown. Retrying a different slot can reopen
the group before the worker sees the original job's grader-only request. The worker
still honors that stored request and preserves the stopped slot's agent output.

Resume reuses the private payload from submit. Platform gateway keys last 16 days from
issuance (`VIRTUAL_KEY_DAYS` in `litellm_proxy.py`). The job's route stores no key expiry,
so after expiry cancel and use **Run again** to get a fresh key.

When Compute reports a reservation in use before Batch reports RUNNING, the runner skips the short scheduling timeout and keeps the existing total placement deadline. If Batch starts the job before that deadline, the runner clears the placement wake. If the deadline passes first, the runner requests cancellation and waits for a Batch event before settling the retryable capacity failure.

Runner preparation saves its provisional phase hold in the shared HandleStore before a probe or build wait. It saves the cleared hold and resumed placement clock there before publishing the optional checkpoint, then allocates capacity. A replacement host reads the same row without its predecessor's disk; a stale external_ref cannot replace that row. The checkpoint is task-local and optional; stack layer 6 binds it to the owning SQL job row, alongside production preparation, publication verification and permanent-failure settlement. Layer 4 alone does not activate those worker policies.

GCP Batch readiness reads the last completed check for the active deployment and
runner policy. If that policy has no completed check, the lane reports
`not ready: no check recorded`. The control worker records a check at startup and
when runner preparation settles for the selected contract. An older build settles
its own row. A queued job's configured-image probe serves its own preparation when
the shared build row is missing. Startup probes before opening the build transaction,
retries transient faults, and stops on control-lease loss. When startup cannot
establish publication trust, the live control lease records a refusal for the
matching selected reference. After an out-of-band `make build-batch-runner` push,
restart the control worker to record the new check. A prepared launch uses the stored
digest and does not read the registry. Probe, build, a missing binding, and a phase
boundary still check it.

Each adapter inspection returns its own verdict and immutable digest. The launch
keeps that digest in the job or phase that selected it.
Deleting an image during resolution or metadata reads enters authenticated
compatible-publication recovery. Fresh phase checks refuse an unknown worker contract.

Intended-job recovery resumes a candidate handle before provider reads, without clearing the durable preparation pause. A failed read leaves that pause intact; successful adoption or renewed placement saves the resumed clock.

When no reservation preceded the wait, cleanup preserves the intentional quota-skip target. This covers reserve-first disabled, an absent reservation client and SPOT; publication recovery resumes the same retry with its skip-quota label and placement clock.

Schema 7 prevents older workers from resuming a quota release as a reservation-reusing retry. Schema 8 uses the same guard to protect a Pause cancellation in flight and a parked trial. Schema 9 guards a pending grader stop so an older worker cannot replace that grader. Current readers upgrade earlier schemas while retaining phase state and recorded CAS location. Phase-capacity inspection, slot claim and slot restoration refuse newer handle schemas before rewriting any state.

Roll back to a schema-7 worker only after all live Batch jobs with schema-8 handles have settled. A schema-7 reader refuses every schema-8 handle. Restore a schema-8-capable worker to continue any jobs with these handles. The same rule applies to rolling back from schema 9 to 8.

## State changes arrive as events (2026-10-30)

The agent VM's live-relay writes arrive the same way (2026-11-07): the Batch bucket's
`OBJECT_FINALIZE` notification on `jobs/` (`infra/gcpbatch/relay_events.tf`, topic
`ge-batch-relay-events`) lets the worker wake the open trial streams of a trial the moment a
batch, `meta.json` or `restart.json` lands (`live_relay.relay_notice`), and the job's open pages when
its `trials.json` or `harbor.log.tail` does (`live_relay.job_notice`), so the API no longer rereads
the bucket on a timer. It observes the bucket and changes nothing in it.

With `GE_GCPBATCH__EVENTS_TOPIC` set, `client._build` gives every Batch job a
`JOB_STATE_CHANGED` notification on that topic (`ge-batch-events`,
`infra/gcpbatch/batch_events.tf`); unset, jobs end only through the reconcile. A recorded
probe (`.notes/plans/probes/2026-10-30-event-sources/`) showed Batch sends QUEUED to SCHEDULED
and the terminal state, but no RUNNING message, and nothing while a job waits on quota. So
the handle carries what the worker cannot learn from a message: `RunHandle.next_look_at`
(`GcpBatchRunner._next_look`) is the earliest of the quota-hold ceiling or placement budget
and the SCHEDULED placement timeout, None once RUNNING or held for preparation, and the
worker stores it as the row's `due_at`. When the handle names none, a running row of any
lane whose `wait_reason` is `runner_image` gets `due_at` at `runner_image_started_at` plus
`RUNNER_PREPARATION_DEADLINE` (45 minutes), or keeps an earlier future one
(`service._preparation_due`), so a look fails the preparation even when nothing else wakes
the row. One look judges that deadline once, against the time it began
(`service._deadline_now`): a look that straddles it still writes it as `due_at`, and the
next look fails the preparation. A look that has waited on a runner build, or on the registry
read after one, judges by the clock instead, so a spent deadline fails the preparation in
that look. A look that begins after the deadline writes none, and a row waiting for a VM slot gets none. A due time
that passes during a look, before `_arm_poll` checks it, asks for a dispatcher pass, so the
next look follows at once. One that passes after that check notifies the dispatcher through
the row's trigger, which compares it with the start of the transaction. One already past when
the look began (a spent budget while a Batch cancel is pending) asks for no pass; the next pass
picks it up, at latest on the reconcile's wake (300 s by default).
`RunHandle.placement_held` marks a phase holding no live Batch job, waiting for capacity or
a runner image, including a zone hop that still carries its ended job's name until the next
job exists; no event can wake such a phase, so each `remote-lane-reconcile` pass's
local-recovery step retries one oldest held row per run group through `held_heads`. The 10 s batch status sweep
did that until its schedule was removed. Capacity freed outside this system now reaches a
held head within 300 s by default. A held sibling that places (`_arm_poll`) or ends (`finish`:
cancelled, failed or out of hold time) still wakes it at once (`_wake_next_held`). The ended
row's group is read from its execution, so a retry that has already taken its slot does not
stop the wake.
`PhaseRecord.events_seen` counts the status events `_merge_view` has read.
`PhaseRecord.machine_started_at` is when Google began billing the phase's VM. A look reads it once
the phase has run (`_looked`), usage is metered from it
([metering](compute-usage-metering.md#when-a-batch-machines-time-starts)), and placement still goes
by `running_at`. The handle leaves it out until it is known, and an older worker ignores it.
`batch_views(external_refs)` reads the job each running handle names, by name and
concurrently. `batch_look(external_ref, views)` then reports a job whose view shows events
or a state its handle has not seen, or no job at all. The remote-lane reconcile wakes that
job's row every `reconcile_interval_seconds` (300 s; `temporal-orchestration.md`,
Schedules). Until 2026-11-27 the batch status sweep also ran this look every 10 s, one
`GetJob` per running row, and production made 41,607 `GetJob` calls in the 24 h to 01:10Z
that day. The sweep's 10 s schedule is now removed too. Batch publishes only state changes,
so a status event that leaves the state unchanged (`QUOTA_CHECK`, or
`RESOURCE_POOL_EXHAUSTED` on a lane without reserve-first) is now found at the next
reconcile pass instead of within 10 s: passes start every 300 s by default, a pass still running
delays the next one, and `wake_due` then wakes the row. Such an event logs no
`batch event missed`, since it sent no message to lose (`BatchLook.moved`). A stack with no
`batch_events_subscription` (a laptop; the setting is production-only) finds every Batch
change at the reconcile, live state moves included. In the 30 days to that date, none of
10,151 agent phases was recreated for quota, and create to running took p99 95 s. The lists
these reads replace took seconds
whatever they returned. On 2026-11-17, with 10 jobs live, listing the 8,451 kept jobs took up
to 14.7 s, and the list filtered to live states took up to 9.9 s. A job Batch no longer has is
absent from the views, and any other failed read fails the pass, as a failed list did. On the
`gcpbatch` lane, a job in a region since dropped from the settings is now read by name. The
list covered only the regions the settings name, so the reconcile counted that job missing.
`BatchPluginJobs.executions`, the look for plugin runs on Batch, reads each wanted job by name
the same way.
Since 2026-11-30 (STA-128), the scheduled `remote-lane-reconcile` pass calls
`GcpBatchRunner.reconcile(..., live_only=True)` with a lazy `known` lookup over only the
non-active ids the provider returns (excluding `PENDING`/`RUNNING` rows so jobs launched
after the active snapshot stay protected, with zero `known` database queries when idle).
It lists only `LIVE_STATES` Batch jobs concurrently across candidate regions. When a region
fails, `GoogleBatchClient.list_jobs` raises the first error to occur (the transport check
that replays the read depends on it) only after the other regions' lists have finished, so
a sibling read does not outlive the client bundle the runner discards on a transport fault.
A cancelled caller still returns before the region threads finish, as before. It pushes
prefix filters to Compute reservations (`name eq "^ge-.*"`) and Secret Manager (`name:"ge-job-"`),
and resolves/cleans jobs, reservations and secrets in independent phases (caching checked
ids) so an outage in reservations or secrets never blocks lost-lease Batch cancellation.
It still cancels lost-lease live jobs, reports foreign live jobs without touching them, and
cleans leaked reservations and secrets; terminal jobs past `job_retention_seconds` are no
longer deleted by the 5-minute pass and are cleaned by Batch's retention TTL or by the
operator CLI (`ge-api gcpbatch reconcile`, which keeps default `live_only=False`).

## Skill2Env (removed)

Skill2Env conversion was removed on 2026-11-21 (see [Skill2Env](skill2env-authoring.md)), and no phase runner uses the Batch adapter for it. `GcpBatchRunner.client_channels()`, which shared the estate's client bundle with such runners, stays and only tests call it.

## Hosted team wire format

[ADR-0080](../adrs/adr-0080-hosted-team-harness-execution.md) reserves
manifest schema 2 for an agent phase with a version 1 `team_execution`
descriptor. The task archive list must contain just its task digest,
concurrency must be one and the three regrade source fields must be absent
or null. A hosted regrade uses manifest schema 3 and handle schema 11.
Its `team_regrade` identifies the operator revision and the new task archive.
It names one source job and tree, optionally one trial. Ordinary graders use schema 1.

A schema 10 handle carries that descriptor for an agent graded in place.
The worker checks the phase and grading mode. It rejects a grader record
or regrade source ID on that handle. The row and the external reference
preserve the same descriptor
when a worker recovers a preparation hold. Earlier workers refuse schema
10. Other jobs still write schema 9 and omit the optional field.

The worker excludes private channels from team job dumps, including
the judge on a regrade. The agent's
`SecretPayload.team_roles` carries version 1, the job UUID, the contract
digest and a map keyed by seat name. Each entry holds either a credential
with a nonempty environment or a gateway runtime. Scripted seats need no
entry. Encoding and VM reconstruction require matching job and contract,
no more entries than seats and no shared agent credential, gateway runtime
or LiteLLM key. The worker checks names against the stored roster before
activation. The descriptor alone carries only a count.

In `seats.json`, read the seat name from the map key and the optional
`binding` from its entry. Older grants, CLI sign-ins and Cursor or Meta keys omit this field.
The [worker](../adrs/adr-0082-team-credentials.md#private-seat-transport)
sets `protocol` to `messages`, `responses`, `chat_completions`, `openai`
or `gemini`. The client requests `allowed_model`. The upstream receives
`served_model`. They match except on BYOK seats.

| `channel_kind` | HTTPS `upstream_base` | Where the operator reads the key |
| --- | --- | --- |
| `direct` | Provider origin, with any path before the API version (`https://openrouter.ai/api`) | The provider key in `credential.env` |
| `proxy` | Platform origin followed by `/api/cli-proxy/{credential_id}` | `credential.env[credential.proxy_key_env]` |
| `byok` | Gateway origin from the seat runtime | `gateway_runtime.key` |

The binding carries the header choice (`auth_mode` is `provider` or
`bearer`). The key stays in the grant. The worker sets `model_pricing`
to null when it has no rates. A price gives input and output USD per
million tokens and may include cache read and write rates.

Each entry also has an optional `run`, the seat as an ordinary run's
[agent entry](../adrs/adr-0082-team-credentials.md#each-seats-agent-entry).
Grants written before it omit the field, and an operator that does not know it can ignore it.

| `run` field | Value |
| --- | --- |
| `name` | Harbor's name for the harness |
| `model_name` | The model as Harbor's agent class takes it |
| `kwargs` | The class's options, with the picked version, its digests and the effort |
| `env` | Variables for the class. Hub seats read `{key}` and `{base_url}`, which the operator fills |
| `extra_allowed_hosts` | Hosts the seat calls, without the hub's upstream |
| `setup_hosts` | Hosts its install calls |

The judge uses `judge_credential` and `judge_gateway_runtime`. For a team
regrade, the worker omits the seat map and agent channels when it
serializes the secret. The VM rejects seat grants paired with a grader manifest.
Ordinary regrades retain their existing gateway fields.

The worker checks the installed revision before placement, including on recovery.
`SecretPayload.approval` holds the installation, actual runner pin and SHA-256
of the phase manifest. It carries the effective contract for the agent only.
The VM checks these inputs before materializing the task.

Batch does not retry a hosted operator task. On a failed Spot job, after
checking cancellation, the worker reads task zero in the reported group.
A status event with exit code 50001 records `spot_preempted`. The job releases
its secret and capacity. The group can replace one slot under its existing
retry and spend limits even if the failed attempt retained partial evidence.
Zero retries leaves it failed. A standalone job has no group replacement.
A duplicate terminal notice reads back the saved outcome.

## A team as an ordinary task

`TeamRolePayload` holds either an operator's contract digest or a `roster`, the
launch's team in the form of `task.toml`'s `[metadata.team]`. A job with a roster
(`JobSpec.plain_team`) runs and is graded as an ordinary task is, with manifest
schema 1 and handle schema 9. The rules above for a descriptor or an operator do
not apply to it. Every new team launch is one ([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md)).

- **When it is on.** `GcpBatchRunner.submit` takes the job when the release
  carries a `team_harness-*` wheel. Without one it answers "hosted team
  execution is not enabled", as it does for a hosted team with no operator.
- **Grants.** The keys of `seats` are names from the roster. Each entry needs its
  `run`. `picked` is true when the launch chose the agent's CLI in place of the
  task's own command. The grading VM drops the agents' grants with the credential.
- **The class.** `LocalHarborRunner` gives the job's one agent the import path
  `team_harness.harbor:PlainTeam`, and the variable `TEAM_SEATS_FILE` names a
  `0600` file on the runner's host. The file holds `team` (the roster) and `seats`
  (`picked`, `name`, `model_name`, `kwargs` and `env` for each agent with a grant).
  `name` is Harbor's name for the harness, or `module:Class` for one of our own.
- **Sign-ins.** The runner fills `{key}` and `{base_url}` for an agent behind the
  gateway or a CLI proxy. A sign-in file goes in a folder of the agent's own,
  since two agents on one CLI would write the same file name.
- **Hosts.** Setup may reach the package hosts (`INSTALLER_HOSTS`) and every
  agent's install hosts. These include the hosts of the vendor's own install
  script (`installers` in `REVIEWED_HOSTS`), which a plugin's install line runs:
  `chatgpt.com` and `releases.openai.com` for Codex, `claude.ai` for Claude Code.
  An ordinary run's setup leaves them closed. The run may reach the setup hosts,
  as in any task whose `[agent]` sets no network of its own, and the model hosts of
  all agents. So a team with Codex can also
  reach `releases.openai.com` while it works, and so can a grader that inherits the
  task's network. The agents share one container, so each can reach the others'
  hosts. A plugin's install line that needs any other
  host works only when the task's `allowed_hosts` names it; without that the
  line fails, and the trial ends in setup with its error.
- **Machine.** The agent VM is sized as any other task's. `shape.agent_phase_need` holds
  that sum for the launch and for the
  [team preview](run-submission.md#team-workflow-preview-sta-1070).
- **Secret size.** One secret holds every agent's sign-in, and Secret Manager
  takes 65,536 bytes. `SecretPayload.for_phase` leaves out the base64 copy of a
  Codex login, which only a verifier reads. `SecretPayload.stored` packs the
  payload with lzma, and `read_secret_version` expands it on the VM, where it
  still reads the zlib form stored before 2026-12-24. All other jobs' secrets are
  stored as before.

## A launch from the package's own start.sh

A job config with `start_sh` ([ADR-0098](../adrs/adr-0098-launch-from-a-packages-start-sh.md))
makes the agent phase run the task package's `start.sh` in place of Harbor.

- **Where.** `start_sh.start_sh_container` copies the materialised task to
  `<work>/.operator-<job>/package` in its author's layout (`restore_package`, which
  `se task pull` shares) and creates a container of the runner image with the VM's
  Docker socket. Both folders are mounted at the VM's own paths, since the daemon
  resolves the launcher's mounts there. `start.sh` is made executable for its owner,
  whatever mode it was stored with. `uv` comes from the image's
  `/opt/ge/hub-runtime.tar`. When the job's `start_sh.members` changes agents,
  `_write_members` sets their fields in that copy's `task/task.toml` before the
  container is created, keeping the file's other text. With no changed
  agent the file is not opened.
- **Supervision.** `LocalHarborRunner` attaches to that container as to Harbor, so
  its exit code is the phase's. Stop sends it TERM and
  waits up to 60 s for it to end. The containers a launcher started are its own to stop; a launcher that
  runs Harbor as a child and dies first leaves them for the VM's deletion.
- **What ships.** The package's `jobs` is a link to `runner/<job>/jobs`, and only
  the runner folder ships. The package and its container are removed when the phase
  ends, whatever the outcome.
- **Live steps.** `VmLivePublication` watches `jobs` and before each snapshot asks
  `launched_folder` which folder to read: the job id's own, or the only one there.
  The final snapshot asks too, and `adopt_job_folder` renames that folder afterwards.
  Two folders without the job id's show nothing further and are left as they are.
- **Grading.** Unless the job is `graded_in_place`, a grader phase follows as for any
  job, and `_grader_config` drops `start_sh` from its config. The agent phase's config
  has the verifier off, which a launcher never sees, so when `literal_start_sh_args` is
  `None` (omitted `args`, empty `args: []` with `literal_args` unset or `false`, or a
  legacy saved empty `args: []` row) its default arguments end in
  `--disable-verification`. Nonempty arguments, and `args: []` with
  `literal_args: true`, are passed as they are without adding Harbor flags and stay
  `graded_in_place`. When a two-phase launcher job's picked judge has a login
  (`judge_credential` or `judge_gateway_runtime`), `submit` stores the full payload in
  `ge-job-<uuid>-grader` with the worker as its only reader (`held=True`, never granted to the
  runner account), and `ge-job-<uuid>` holds it without that login (`ungraded`, version 1).
  `_advance_to_grader`, which runs only once the agent phase's Batch job has succeeded with
  `done.json` (so the agent phase cannot resume), promotes that payload onto `ge-job-<uuid>`
  as the next version via `promote_secret` (enforcing exact equality against the prior ungraded
  payload, reusing an equal latest version on retry, and never recreating a missing secret),
  deletes `ge-job-<uuid>-grader` immediately, clears `GcpBatchHandle.grader_secret_id`, and
  persists the concrete returned version resource name in `GcpBatchHandle.grader_secret_version`
  (or recovers it via `resolve_secret_version` if interrupted after deleting `-grader`,
  STA-1597). `_secret_version` returns that pinned version for `BatchPhase.GRADER` across
  durable retries rather than `/versions/latest`, while `AGENT` (and rolled-back pre-split
  workers, which ignore `grader_secret_version` and therefore remain subject to any Secret
  Manager `latest` alias lag) read `ge-job-<uuid>/versions/latest`. After promotion a
  rolled-back pre-split worker deletes `ge-job-<uuid>` normally; before promotion, drain
  in-flight separated `start.sh` agent phases before rolling back to a pre-split worker (same drain rule as ADR-0036), as any leftover `-grader` secret remains
  worker-only until a newer worker reconciles. Every terminal path deletes `secret_id` and any
  held `grader_secret_id`, and `reconcile` matches only exact canonical `ge-job-<uuid>` and
  `ge-job-<uuid>-grader` names (`_secret_job_id`), preserving any unrelated suffix on a known
  inactive UUID. For a two-phase launcher with saved gateway seats, `submit` instead writes
  a separate worker-only grader version without the launcher gateway inputs. Once the agent
  phase ends, `_advance_to_grader` grants the recorded runner account access to the
  grader secret and deletes the agent secret, including its earlier versions. The
  grader reads the pinned version under the configured project. An interrupted
  handoff reuses that version. With neither gateway seats nor a judge login both phases
  read one secret. `_build_spec`
  leaves the grader only the `task_secrets` that `TASK_SECRET_ENV_NAMES` lists, not the
  launcher's logins.
- **What is skipped.** The launcher's phase approves, pulls and tags no image for the task,
  and its `done.json` carries no `harbor_commit`.
- **Refused.** `run_phase` raises `PhaseSetupError` for a grader phase, for more
  than one task and without a runner image.

## Hosted team image preparation

The API helper `jobs.hosted_team_images` takes a stored task, a hosted
descriptor and the selected Batch image map. It requires an archive and
an accepted version or trusted runtime. `bundles.team_bundle_images` reads
the admission files from that archive. It returns the selected dependencies
for both roles without adding unrelated platform images or creating a job.

The API and VM use `approved_team_images` to check the archive and package
stamp against [ADR-0080](../adrs/adr-0080-hosted-team-harness-execution.md#source-approval-for-one-attempt).
The version must specify `on_demand`, its build network and the exact
source approvals. A selected mirror must keep the approved digest.
The environment must have one main recipe at `environment/Dockerfile`,
use `environment/` as its context and omit the platform or set it to
`linux/amd64`. An image-only environment service would add an import
build and is refused.

Inspection starts at the Compose build target or the last Dockerfile stage
and follows its `FROM` chain. Each explicit platform there must resolve to
`linux/amd64`. A tool stage used solely by `COPY --from` may use another
platform. The separate verifier needs a main recipe or image under the
`tests` role. Its dependencies cannot include an environment recipe.
Hosted preparation rejects separate step verifiers even when a fallback
grader exists under `tests/`.

For the agent, `hosted_team_image` requires the team descriptor and source
build protocol 3. It materializes the manifest's archive and runs
`TaskImageBuilder` once with `--platform linux/amd64 --output type=docker`.
The task image stays in the local daemon. The builder neither exports an
OCI layout for it nor pushes it. The helper yields the inspected `sha256:`
image ID and separate verifier pins. It closes the builder by tag on exit.
A cleanup error propagates on normal exit. During failure or cancellation
the helper logs the cleanup error and preserves the original exception.

## Hosted team operator

`run_phase` restores a [binding](../adrs/adr-0080-hosted-team-harness-execution.md#implementation-boundary)
from the phase secret. For the agent it matches the runner reference and the complete team descriptor.
`matches_operator` requires protocol 3, the descriptor's CAS task and
one `team-harness` agent without options. Attempts and concurrency default
to one and must equal one. The VM ignores `debug` and refuses other config
keys, skill overlays, shared model routes and gateway channels. The operator
digest cannot appear in the manifest's image map as a pin on either side.

The operator image has an Artifact Registry repository of its own,
`ge-team-operator` (`infra/gcpbatch/team_operator.tf`). On it, the trial VM's
account (`ge-batch-runner`) is a reader and the member in
`TF_VAR_operator_impersonator_member` is a writer. Project-wide Artifact Registry
roles apply to it too, so these two grants do not limit who reads or pushes. The
private build takes `infra/gcpbatch`'s `team_operator_registry` output as `--registry`.

The VM stages the egress sidecar and pulls the operator separately.
Once the task image is built, `run_phase` also stages the approved
`verifier_images`. A regrade builds no task image and stages them too.
It pulls each one by digest and tags it with the name the verifier's
Dockerfile uses, such as `ge-verifier:0.4.7`. A failed pull or tag ends
the phase before the operator container exists. A name that already
contains a digest is pulled but gets no tag.
The source builder keeps any registry token on the VM. The operator
receives the local task image ID, verifier pins and selectors in
`request.json` alongside the resolved contract. Its `judge_cli_env` holds the
selected CLI judge's pinned version and artifacts and the variables that stop
a CLI updating itself. All of Harbor's judge pins are listed there, and an
unset one is empty. A regrade skips the task image build. It receives the
verifier pins, `judge_cli_env`, `judge.json`, a read-only source tree and a
local Harbor regrade request, with no agent or `seats.json`.
For the initial trial, separate `seats.json` and `judge.json` files hold the role
payloads. These owner-only files live outside the job and task trees.
The VM mounts their directory at `/run/ge-operator` read-only. It also
mounts the task read-only and gives the trusted operator access to the
Docker socket and writable `jobs` and `evidence` directories. The container
has a read-only root, a temporary `/tmp` and Docker logging disabled. It inherits
nothing from the VM, so `docker create` also passes `--env=HARBOR_TELEMETRY`, `0`
unless the runner process holds another non-empty value
([why](lane-contract.md#harbors-usage-reports-are-off-on-every-lane-2026-12-24)).

Docker creates the container with `--pull=never`. The supervisor starts
it by ID using `docker start --attach --interactive`. The operator reads
the single-trial YAML on stdin. For an agent phase, its one agent has the
name `team-harness` and the installed import path. Harbor runs the import
path, and the live view knows the trial by the name. The supervisor
forwards TERM and INT to the attached client and records the exit code.
If the supervisor dies
without a receipt, the runner stops a surviving client group after matching
the launch nonce and kernel process identity. The VM waits for submission
and supervisor exit before removing the container and retiring its files.
Recovery and teardown find containers by job UUID even if Docker lost
the create response. The builder keeps the task image until teardown.

## Hosted team sizing

For [ADR-0080](../adrs/adr-0080-hosted-team-harness-execution.md),
`JobSpec.team_execution` supplies a frozen roster count and optional operator
requests. Batch can calculate the shape for one matching task and trial.
With no installed operator, a fresh submission stops before manifest and
secret writes. An existing handle can still be adopted. The Bespoke
runner below keeps its own formula.

An absent environment Compose file adds no services. For a hosted team,
a failed bundle read, an unparseable Compose file or an unreadable declared
limit or replica count leaves no shape or kept quota need. Ordinary jobs
keep the Compose fallback described above.

`shape.hosted_team_shape` takes the bundle and frozen descriptor and sizes the
machine, disk and deadline of a job that stored an operator contract. The team
preview no longer uses this calculation.

The calculation takes the largest vCPU, memory and storage totals
independently across these intervals. Add each interval's operator requests
times their replicas, including sidecars, caches, fixtures and evidence still
on disk. Declare a retained file in each interval that holds it.

| Interval | Compute before operator requests | Storage before operator requests |
| --- | --- | --- |
| Build and setup | One task environment | Writable space for each member and the hub |
| Play | Hub and every seat, plus shared Compose demand above the declared main limits | Same writable space |
| Seal and export | One task environment | Writable space and a collection copy |
| Isolated verification | Verifier environment | Both copies and verifier storage |
| Cleanup | Operator requests alone | Both copies |

Each member and the hub use the task's limits, defaulting to 1 vCPU and
2,048 MiB per missing limit. Deferred and scripted seats count. With
`verifier_overlap`, play also includes the verifier's compute and storage.
Eleven seats and a hub at 2 vCPUs and 4,096 MiB each need 24 vCPUs and
49,152 MiB. A concurrent 1 vCPU, 2,048 MiB verifier raises that to 25 vCPUs
and 51,200 MiB before host reserve.

`sized_for` tries an extra 2,048 MiB once, then retries without that reserve.
A named CPU type sets a floor. If any effective verifier pass, or a Compose
service other than `main`, omits CPU or memory, the configured type also serves
as a floor when no type was named.
Declared limits can still raise the size. An unsupported base family, an oversized
request or a GPU request yields no hosted shape. For task declarations,
count the task environment and the effective verifier of each pass. A step
can override a root GPU verifier with a CPU environment. An explicit GPU
request in the sandbox settings still rules out a CPU shape. The worker's
[quota calculation](../runbooks/worker-loop.md) fits the selected host to
each candidate. A GPU-led group keeps this trial on its own CPU host.

The disk adds OS and image space under the existing Batch factors. The
simultaneous storage peak already includes collection and must fit in full.
The named or configured disk floor and measured or kept disk still apply.
A missing task declaration file or unavailable image size leaves no kept
need. The single agent deadline counts task and verifier builds, agent
and verifier time with Harbor multipliers, phase overhead and the operator's
unscaled setup and seal seconds. The usual Batch floor and ceiling apply.

## Multi-Sandbox Team Runner (`ge-docker`, 2026-12-07, STA-571)

Team evaluations (`team-agent`) run on a single GCP Batch VM (`graded_in_place=True`, `at_once=1`, `waves == trials`, `n_concurrent_trials=1`) so the shared verifier grades the hub's team repository and board state directly. The batch-runner image stages pinned `bespokelabs-sandbox` (`a96416dd5b86`, source-staged at `/opt/ge/bespokelabs-sandbox` without a wheel build so `images/batch-runner/build-backends/` needs no `setuptools`), `docker==7.1.0` (locked in `uv.lock`), the pinned `multi-agent-harness` checkout (`dbec43ff757c`, `harness/` at `/opt/ge/multi-agent-harness`, both added to `sys.path` via `ge-team-toolchain.pth` so `hubruntime.build_wheel()` reads `pyproject.toml` unmodified), and a pre-baked hub runtime archive (`/opt/ge/hub-runtime.tar` carrying SHA-256-verified `uv 0.11.28`, managed Python 3.12, and the `hub-constraints.txt` venv). `GeDockerSession.expose_port()` extracts `/opt/ge/hub-runtime.tar` into the hub container before `TeamEnvironment._install_runtime()` runs, eliminating runtime downloads from `astral.sh` and PyPI.

1. **Isolation (`ge_core.harbor.ge_docker_backend`):** `GeTeamEnvironment` registers `ge-docker` in `bespokelabs.sandbox.backends.BACKENDS` inside the Harbor subprocess and delegates unmodified to `multi_agent_harness.harbor.environment:TeamEnvironment` with `backend="ge-docker"` and `hub_size_at="start"`. Each hub and agent container shares its own network namespace with a pre-staged `harbor-egress-sidecar` (`sidecar_local_name()`) while dropping `NET_ADMIN`/`NET_RAW` on the workload container; sidecar readiness waits on the followed log stream up to Harbor's 60 s egress sidecar deadline (`harbor/environments/docker/docker.py:1565`) and closes the stream on timeout so partial teardown runs cleanly. `GeDockerClient.create()` mounts an anonymous Docker volume at `/run/multi-agent-harness` on every `ge-docker` container (hub, agents, and verifiers, since `create_options` passes no role label to `ge-docker` and volumes use disk rather than RAM) so `/proc/self/mountinfo` lists it and Harbor's `ContainerStateRecorder` (`excluded_paths`) keeps hub secret files out of `state/files` and run-tree CAS while `put_archive`/`get_archive` continue to work unchanged; `GeDockerSession.destroy()` and `_cleanup_partial()` pass `v=True` to `container.remove()` (including removing created-but-unstarted boxes by name and retaining `_container` on non-`NotFound` errors for retry) so the volume is deleted on teardown. Each agent attaches to the hub over its own `--internal` Docker bridge (`ge-team-link-<id>`), reaches only the hub gateway port (`:8080`, enforced by an in-netns `nft` table `ge_team_hub_port`), and is blocked from peer agents, VM host bridge gateways (`!gateway` in `network-policy bypass`), GCE metadata (`169.254.169.254`), and unapproved internet hosts. All packet rules live inside container network namespaces; the host firewall is never modified, and removing the containers removes all rules. `ge-docker` executes commands with blocking `docker exec` and does not poll (upstream `multi-agent-harness` keeps its own in-VM timers unchanged per principal ruling 2026-12-07).
2. **VM sizing (`ge_core.gcp_batch.shape.team_vm_resources`):** Team jobs size the VM to `n_agents * agent_cpus + hub_cpus` and `n_agents * agent_memory_mib + hub_memory_mib + HOST_RESERVE_MIB` (`2048 MiB`, with `1` vCPU / `2048 MiB` defaults per container when `task.toml` omits `[environment]` limits), always at `at_once=1`.
3. **Hub-proxy gateway bridge (`ge_core.harbor.team_environment`, 2026-12-08, STA-571 PR 2a):** When `LocalHarborRunner` prepares a `team-agent` job with `GatewayRuntime`, it writes the gateway payload to a `0600` (`O_CREAT|O_EXCL|O_NOFOLLOW`) `secrets/team-gateway.json` file (kept across multi-trial runs and wiped by `discard_secrets` on terminal cleanup) and passes only its path as `ge_gateway_file` in `environment.kwargs`, keeping `GatewayRuntime.key` out of `agent_env`, non-gateway `verifier_env`, `_child_env`, `job.yaml`, and `agent["extra_allowed_hosts"]`. `GeTeamEnvironment` reads `ge_gateway_file` via `O_NOFOLLOW`, passes `model_upstream` (and explicit `budget_usd`/`agent_budget_usd` when set) into `TeamEnvironment`, binds a coroutine-scoped `ContextVar` around `multi_agent_harness.harbor.upstream.resolve` (with zero `os.environ` writes) so the hub proxy targets GE's OpenAI and Anthropic gateway endpoints with `GatewayRuntime.key`, overlays GE's route pricing onto upstream `proxy/pricing.json` (`PROXY_PRICING=/var/lib/multi-agent-harness/pricing.json`), and locks `/run/multi-agent-harness/*` (`proxy.env`) to `0600 root:root` in `_start_services` while agents hold only per-agent opaque tokens (`multi-agent-harness-...`). Separate verifier mode strips `ge_gateway_file`.

4. **Sequential roles (STA-893).** GE resolves `role-relay` to its installed
   strategy. Batch materializes the task's whole bundle, including `team/`,
   and Harbor passes its `environment/` directory to the team runner. Task
   data assigns roles, prompt files, time limits and writable folders. The
   hub permits pushes to main only within a role's folders, from its launch until
   its folders are collected, and checks
   the incoming commits as well as the final tree. Before that collect, the
   runner kills every process the role left in its `ge-docker` sandbox,
   sparing PID 1 and live execs, and commits on main from the hub, which
   refuses a push from that role still in flight. Refresh and collection both
   use fresh Git directories and the harness credential store, ignoring the
   seat's Git settings. After collection the runner commits on main again.
   Harbor exports main and
   starts a separate `ge-docker` verifier container when the task declares
   separate mode. That container receives the declared artifacts and runs on
   the same Batch VM. Shared verification still runs on the hub.
