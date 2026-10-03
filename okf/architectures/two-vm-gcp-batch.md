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
timestamp: "2026-10-03T00:57:05Z"
status: stable
sources:
  - "docs/benchmark-onboarding.md"
  - ".notes/planning/cloud-provider.md"
  - ".notes/tickets/functional/138-run-flow-architecture.md"
  - ".notes/tickets/functional/done/182-infrastructure-failure-retry-policy.md"
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "services/api/src/ge_api/services/sandbox.py"
  - resource: "services/api/src/ge_api/services/task_runtime_backfill.py"
  - resource: "packages/ge-core/src/ge_core/live_relay.py"
  - resource: "packages/ge-core/src/ge_core/live/vm.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/objects.py"
  - resource: "services/api/src/ge_api/services/runner_handles.py"
  - resource: "services/api/src/ge_api/services/run_purge.py"
verified:
  by: "claude-opus-5-5"
  at: "2026-10-03T09:32:22Z"
  method: "Compose review round 12 (2026-10-03, Codex on PR 659): the shared-runtime section states the parse-time node limit and the plain-hostname rule; read against compose_networks._ComposeLoader.compose_node and _check_extra_hosts; docker run --add-host with a newline in the host wrote a second /etc/hosts line on this box; test_compose_bridge_networking.py green."
  details: "Earlier: Compose review round 10 (2026-10-03, Codex on PR 659): the shared-runtime section states that only Compose value types load; read against compose_networks._plain; test_compose_bridge_networking.py green; census recount unchanged at 304. Earlier: Compose review round 8 (2026-10-03, Codex security on PR 659): the shared-runtime section states both alias-expansion caps; read against compose_networks._expanded_size, _MAX_EXPANDED_NODES and _MAX_EXPANDED_CHARS; test_compose_bridge_networking.py green. Earlier: Compose review round 6 (2026-10-03, Codex security on PR 659): the shared-runtime section states the alias-expansion cap; read against compose_networks._expanded_nodes and _MAX_EXPANDED_NODES; test_compose_bridge_networking.py green. Earlier: Compose review round 4 (2026-10-03, Codex on PR 659): the egress sentence lists hostname and extra_hosts beside ports and expose; read against compose_networks._JOINED_NAMESPACE_KEYS and _check_egress_sidecar; a live Harbor run of rh-swe-bench's extra_hosts file under allowlist failed with Docker's host-mapping conflict. Earlier: Compose review round 3 (2026-10-03, Codex on PR 659): the shared-runtime section names the fields refused beside a network_mode, the loop refusal and the single-pass chain walk, and that the egress rule covers only Harbor-loaded files; read against compose_networks._check_service_network, _check_namespace_chains and source_environment.start; test_compose_bridge_networking.py green. Earlier: Egress sidecar Compose rule (2026-10-02, Codex on PR 659): the shared-runtime section says a service the egress sidecar joins may not keep expose or ports; read against compose_networks._check_egress_sidecar and egress_controlled_phases, source_environment.start and Harbor docker.py _egress_controlled_service_names; test_compose_bridge_networking.py green. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no claim here names. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no two-VM or GCP Batch claim here moved; read against the diff. Earlier: Grader failure stage (2026-09-30): the grader-only regrade section says a FAILED Batch phase reports its own phase as the stage (batch_job_failed), so a crashed grader regrades on retry; re-read against gcp_batch_runner.py status() and service._record_terminal_failure; test_a_failed_batch_phase_is_recorded_under_its_own_stage red then green. Earlier: Runner provider guard (2026-09-30): the runner-image paragraph adds the wrong-provider refusal (entrypoint_for vs GCP_RUNNER_MODULE) and per-provider repositories in the build script; re-read against gcp_batch_runner.py, gcp_batch/registry.py and build_batch_runner_image.py; four tests red then green. Earlier: Attestation only (parity lane C, 2026-09-30): config.py gained only the derived Settings.cli_home_root property; re-read the gcpbatch settings this note cites, unchanged. Earlier: No local task data (2026-09-29): gcpbatch submit reads admission files only and runtime_from_storage lost its whole-bundle fallback; phase-tree slicing unchanged; re-read against sandbox.py resolve_run_group_sandboxes, task_runtime_backfill.py, batch_scratch.py and gcp_batch/runner.py; test_no_local_task_data.py and test_task_runtime_backfill.py green. Earlier: Zone stock-out placement (2026-09-28): Phase 2 provisioning now says the grader keeps its hold and never moves the group decision, as gcp_batch_runner.py _place reads the decision after a probe only in the agent phase; the rest re-read against the runner with no other change; ge-core runner suite green. Earlier: Main VM layer 1 (2026-09-28): RunnerSettings.code_wheels_dir lets a deployed image supply the shipped wheels instead of a checkout; re-read against config.py and runner_code.py; ge-core test_runner_code green. Earlier: Invite friends (2026-09-25): re-read against activities.start_workflows, JobService.allowed_lanes and service._served_environments (Studio claim_environments) after merging PR 503. Earlier: Invite friends (2026-09-25): read against ge_worker service._served_environments and the retry entry points; test_aws_batch_lane served-lane test fails before and passes after. Earlier: Invite friends (2026-09-25): read against config.py RunnerSettings, routers/jobs.py, routers/run_groups.py and run_group_lanes.lane_readiness; allowlist tests in test_jobs_api and test_run_groups_api green. Earlier: Runner code per job (2026-09-23): the automatic image preparation section now describes _create shipping the wheels and _runner_image refusing a differing or unlabelled image at submit and every phase; the live-publication and source-build paragraphs no longer say the image carries the live code or the protocol; re-read against gcp_batch_runner.py and runner_contract.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): config.py gained two top-level Settings fields, harness_versions_enabled (default off) and harness_version_window (default 20), for the harness version picker; re-read the settings this note documents, none of them changed. Earlier: PR 464 review round 4 (2026-09-22): the pointer is written before the boundary object, a lost object still resets a returning viewer, and a full page is judged on the raw listing count; re-read against live_relay._sync_trial, batches and steps. Earlier: PR 464 review round 3 (2026-09-22): the boundary past a full page is found through the trial's restart.json pointer the push writes, not a capped name listing; re-read against live_relay.RESTART_POINTER_NAME, _sync_trial and _latest_boundary. Earlier: PR 464 review round 1 (2026-09-22): the boundary object has its own name, so a pre-450 reader skips it, and a full page is followed by a name-only boundary lookup; re-read against live_relay.boundary_object_name, _latest_boundary and LiveRelayReader.steps. Earlier: PR pre-review fix (2026-09-22): an ordinary batch no longer serialises `restart: false`, so a reader one release behind still parses it; sentence added and re-read against live_trajectory.LiveStepBatch and live_relay._BOUNDARY_BATCH. Earlier: Ticket 450 (2026-09-22, controller): the live-publication paragraph now covers a replacement VM that dies before its first step -- LiveRelayPush writes a boundary LiveStepBatch (no steps, restart: true) on a fresh push's first sync when the store already holds a prior sequence, and LiveRelayReader.steps treats it like a step-1 batch; re-read against live_relay.py and live_trajectory.py; ge-core live/relay suite and the API trial-stream suite green. Earlier: 456 controller rework (2026-09-21): the key denylist became an allowlist from a census of the bundle store, the short volume split respects variable braces, platform log-path variables are permitted as whole sources and a shipped .env is refused; re-read against compose_networks.py and checked against all 66 stored Compose files (0 verdicts changed). Earlier: Ticket 456: invariant 4's caveat is corrected -- task Compose is now refused `privileged`, `cap_add`, `pid: host` and host bind mounts, with no per-dataset exception; the validator, invariants and test evidence are documented in okf/architectures/aws-batch.md, which this note points to rather than duplicating. Earlier: PR 449 review round 1 (2026-09-20): invariant 5's heading now scopes immutability to sha256/ and names jobs/ as mutable shared scratch; re-read against infra/gcpbatch/main.tf. Earlier: ticket 454 (2026-09-20): security invariants 4 and 5 added (metadata guard plus host-network runner, prefix-scoped runner grants); written against gcp_batch/client.py, infra/gcpbatch/main.tf and gcs_storage.py, with the live probe results; pre-PR review round: the guard now waits for dockerd and adds its rule once, invariant 5 names the shared jobs/ scratch as residual, and the soft-delete window is declared; test_gcp_batch_runner and test_run_bucket_access 189 passed. Earlier: ticket 453 (2026-09-20): added that the batch bucket is the run record and carries no delete rule; written against infra/gcpbatch/main.tf, infra/awsbatch/region/main.tf and the live bucket configuration; test_run_bucket_retention red then green. Earlier: 2026-09-20: the live-publication section said the live modules are part of the runner contract digest; that stopped being true with ticket 426. Corrected against runner_contract.py and confirmed on the dev host: the worker log shows the 2026-09-17 image loaded and eight gcpbatch jobs launched by a post-446 worker without refusal. Earlier: tickets 446 and 448: the pushed stream opens on the task instruction, and a retried VM's restart is announced with a reset event the client clears on; re-read against live_relay.py, routers/trials.py and web/src/data/trial-stream.ts; relay, stream and web stream tests green, not a full-suite run. Earlier: 445 pre-push review, finding 4: a read stalled on an unreadable batch is named and streamed as degraded; sentence added and re-read against live_relay.py and routers/trials.py relay_events. Earlier: ticket 445 D6: the scratch-tree paragraph now states the sliced extraction, the manifest receipt and the attested_tree rule with its four refusals; re-read against batch_scratch.py, batch_evidence.py and test_gcp_batch_evidence.py. Earlier: ticket 445 second half: the live relay paragraph was rewritten after deleting LiveRelayPull, the rotation cursor and stash_live_state; it now states that the API reads the relay prefix through LiveRelayReader with bounded reads, that _materialise stages and renames and replaces an unmarked tree, that ingest still needs the whole tree because batch_evidence._job_reason re-hashes it, and that discard_output runs after the terminal ack; re-read against live_relay.py, batch_scratch.py, gcp_batch_runner.py and the named tests. Earlier: ticket 445: gcp_batch_runner.py collect() now re-extracts a missing result and live_relay.py stash_live_state moves every pull-written file; the live relay paragraph was rewritten to state both and re-read against the code. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); nothing this note documents changed; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. 426 / PR 424 (rebased onto #418, 2026-09-17T11:35:55Z): runner contract is the manifest schema plus the Harbor pin; the snapshot probes its own contract before a build; ge-core runner/contract/provenance suites 264 passed; then as before: PR 418 r4 (2026-09-17T02:55:00Z): live_relay.py, live/vm.py and gcp_batch/objects.py declared as sources; one relay pull is budgeted across trials (16 trials in rotation, 64 batches, 32 MiB, bounded discovery listing) and the worker settles the pull before status and cancel; relay, GCP runner live and worker durability suites green, repo-wide mypy clean; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: 414 layer 1 (PR 416): run_phase runs VmLivePublication beside Harbor on the agent phase and pushes scrubbed live objects through the relay prefix; live modules in the runner contract; test_gcp_batch_runner_live and test_live_vm green, ge-core CI-style suite 2595 passed; then as before: PR 392 r1: estate cap boot_disk_gb_max at preflight; worker group placement fits by the job's disk; then as before: ticket 415: boot disk default 50 GB, per-launch sandbox.disk_gb rides handle, Batch request and placement fit; then as before: per-job materialise lock: two concurrent terminal polls of one job materialise once with no error (test_two_concurrent_terminal_polls_materialise_once_without_error); ge-core gcpbatch suites 221 passed; then as before: PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: Reviewed shared Settings diff for AWS-only schema isolation; GcpBatchSettings validation and placement behavior are unchanged. Focused config regressions passed. No GCP deployment or live acceptance claimed. Prior evidence: Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP registry refresh evidence: 46 focused tests and one real Docker hostile token-realm fixture passed; no cloud acceptance claimed. GE-265A prior evidence: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. GE-265B integration with main PR289: 151 focused API admission/readiness/CLI tests and 71 AWS lifecycle/provenance/GCP runner tests passed. Source approvals use explicit central digests or same-digest mirrors without catalog alias selection; foreign and stale AWS targets refuse before allocation. Shared task-bound central registry flow and protocol-1 compatibility are preserved. No cloud deployment or live acceptance claimed. Prior evidence: 233a: main merged after PR 291 (frozen gateway channel); ensure_ready checks every enabled region's runner image once per digest and feeds those labels to provenance without a second read; then as before: 233b round two: ensure_ready checks every enabled region's runner image schema once per digest (test_ensure_ready_refuses_a_non_home_region_stale_image); sources re-verified by the focused suites after the frozen-channel change; then as before: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming main evidence: 232 follow-up reconciled with main 744608c4, preserving source protocol 3 and private token-channel contracts. 92 focused admission, Compose, source-build and token-channel tests passed with 11 Docker tests deselected; three mocked Terraform transitions passed. Verified retained execution-role permissions, distinct central role selection, exact pinned-reference inspection sizes and digest-matched alias fallback. Task schema/API/generated-job-config inspection disproves task.toml extra_docker_compose propagation; direct Harbor overlays retain runtime validation. No deployment or live cloud acceptance performed. Earlier: Bridge-safe task Compose (2026-10-02): invariant 4 and the shared-runtime section now list what task networking may set (Compose-made bridges, aliases, network_mode none or a sibling service, extra_hosts off metadata and link-local) and what stays refused (name, external, other drivers, driver_opts, ipam, enable_ipv6, host, bridge, container:, privileged, non-default cap_add); read against compose_networks.py and gcp_batch/client.py METADATA_GUARD; test_compose_bridge_networking.py green and a local reproduction of the guard blocked every allowed form. Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Earlier: EC2 lane layer 2 (2026-10-02): read the allowed-lanes paragraph against deployment_switches.py and env.example; sandbox.py's gcpbatch path is unchanged apart from the gateway refusal naming the lane. Earlier: Store-nothing layer 5 review (2026-10-02): LazyFiles.stream now refuses over INGEST_READ_MAX_BYTES as a whole read does (read against task_tree._capped and collect_verifier_stdout); the runner-handle paragraph says load_phase_tree serves the row's handle at <job_id>/handle.json instead of the deleted _materialise receipt."
  status: pass
stale_after: "2027-08-29"
covers:
  # Deleted in SN-U11; kept so a change at this path still maps here.
  - "packages/ge-core/src/ge_core/batch_scratch.py"
  - "packages/ge-core/src/ge_core/harbor/compose_networks.py"
  - "packages/ge-core/src/ge_core/harbor/source_environment.py"
  - "docs/implementation/central-image-registry.md"
  - "packages/ge-core/src/ge_core/harbor/batch_evidence.py"
  - "images/batch-runner/Dockerfile"
  - "scripts/build_batch_runner_image.py"
related:
  - "okf/architectures/content-addressed-storage.md"
  - "okf/architectures/oidc-byok-vaulting.md"
  - "okf/runbooks/benchmark-onboarding.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
  - "okf/schemas/task-toml.md"
implements:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
supersedes:
  - "docs/benchmark-onboarding.md"
---

# Two-VM GCP Batch Execution Architecture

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
    |   |   4. Streams trajectory & agent actions via SSE                |   |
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
    |   |   6. Signs output with _ge_evidence_authority="batch_attested" |   |
    |   +----------------------------------------------------------------+   |
     ========================================================================
```

## Core Execution Lifecycle

### Phase 1: The Agent Virtual Machine
1. **VM Provisioning**: GCP Batch provisions a compute instance (typically `n2-standard-4` or spot instance) utilizing a pre-baked resident boot image (`ge-batch-<dataset>`). Its pd-balanced boot disk is `GcpBatchSettings.boot_disk_gb` (50 GB; Google's stock Batch image is 30 GB, an apex world asks 20 GB) unless the launch names `sandbox.disk_gb` (30..2000 by shape, capped at the estate's `boot_disk_gb_max`, 500, at preflight; ticket 415), which rides `job_submissions.sandbox_disk_gib` → `GcpBatchHandle.boot_disk_gb` into both phases' Batch requests and into the `SSD_TOTAL_GB` placement fit on both the runner's and the worker's group-sizing path; retries keep the source job's disk. A baked image must be baked at or below the disk it will boot on.
2. **Container Launch**: The runner container initializes the agent container (`<dataset>-env:<ver>`).
3. **Credential Scoping**: Only agent-scoped credentials (e.g., OpenRouter API key, model gateway token, or subscription OAuth session) are injected into the agent environment. Judge credentials and rubrics are absent.
4. **Execution & Streaming**: The agent harness interacts with the environment tools and shell. The runner monitors execution and streams trajectory chunks back to the central platform.
5. **Artifact Extraction**: Upon completion or timeout, the runner extracts only the file paths explicitly declared in `task.toml` under `artifacts = [...]`. These files are hashed, bundled, and uploaded to CAS.

### Phase 2: The Grader Virtual Machine
1. **VM Provisioning**: GCP Batch provisions a clean, isolated grader instance running the grader image family. The grader starts at the agent's final candidate and zone and never moves the run group's placement decision. After a successful reservation insert it keeps its hold and creates, even while the agent group's decision reads a zero wave (2026-09-28; placement itself is in the worker runbook's run-group placement section).
2. **Verifier Build**: The runner mounts the Phase 1 CAS artifacts into the workspace and builds the task verifier (`tests/Dockerfile`) on top of the resident base image (`<dataset>-grader:<ver>`).
3. **Judge Ingestion & Execution**: The runner injects LLM judge credentials (`REWARDKIT_JUDGE`, `OPENAI_API_KEY`, etc.) and executes `tests/test.sh`.
4. **Scoring & Reward Packaging**: RewardKit executes deterministic checks, heuristic evaluations, or LLM-based rubric grading, emitting structured `reward.json` and `reward-details.json`.

## Resident Boot Disk Image Baking

To eliminate cold-pull container latency during distributed batch runs, General Environments implements a resident boot image baking workflow:

- **Golden Image Family**: Boot images are created under the `ge-batch-<dataset>` image family via Packer/Terraform (`infra/gcpbatch/`).
- **Pre-cached Layers**: All heavy base layers (`<dataset>-env`, `<dataset>-grader`, and `batch-runner`) are baked directly into the root filesystem.
- **Sub-Second Warm Start**: VM instances transition from boot to container execution in under 2 seconds without network image pulls.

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
(`gcp_batch/runner.py` `materialise_bundle`). `runtime_from_storage`, behind
`ge-ingest task-runtime-backfill` and the worker's index sweep, reads the same
view and has no whole-bundle fallback for source builds or tarballs. Since
SN-U11 (2026-10-01) the worker keeps no phase tree at all: ingest reads the
shipped manifests from the bucket (below).

## Grader-Only Regrade of a Foreign Job's Output (ticket 182)

A run-group retry for a `capacity_unavailable` failure in the grader phase
must not re-run the agent phase: its output is already retained -- but only
when the source structurally backs exactly one slot (one target, one
sample), since Harbor's regrade action reprocesses every trial the source
tree contains and there is no verified per-trial selector to narrow it
further; a multi-slot source takes the ordinary agent-replacement path
instead (`_is_grader_regrade`). A phase whose Batch job ends FAILED reports its own
phase as the stage (`batch_job_failed`, not automatically retried), so an operator
retry of a crashed grader regrades the retained output; before 2026-09-30 it fell to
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
   job result").
2. Merges sandbox images through the same reserved-name collision check
   (`sidecar_local_name`, platform images) a normal submit applies, so a
   regrade cannot silently replace the egress sidecar or a platform image.
3. Constructs the `GcpBatchHandle` already in the grader phase, with a
   synthetic `agent` `PhaseRecord` carrying only the retained `output_digest`
   plus `regrade_source_job_id` (the id that digest's layout actually uses)
   -- the same state a normal job reaches once its own agent phase
   completes, so placement (KTD5/KTD10/KTD13) needs no changes to place it.

The agent phase is never placed for such a job. `RunHandle.retained_output_ref`
(`cas:<digest>:<job_id>`) is populated from `typed.agent.output_digest` and
`typed.regrade_source_job_id or typed.job_id` by the shared `_run_handle()`
helper whenever an agent phase has completed, so a later grader-stage
failure always has a durable, correctly-attributed reference to regrade --
not just a locally materialized directory a different worker instance
cannot reach, and not a job id that silently drifts across a chain of
regrades.

Nothing of a finished phase is materialised on the worker since SN-U11
(2026-10-01): `_materialise`, its per-job `.materialise.lock` and the race it
guarded (a second poller seeing a half-written `agent/`, 2026-09-14) went with
the trees. Two pollers of one job each read the same manifests from the bucket.

## Security Invariants and Scrubber Guarantees

1. **Strict Credential Segregation**: The Agent VM is architecturally denied access to verifier tokens, rubric definitions, and gold solutions.
2. **Log and Output Scrubbing**: All stdout/stderr streams and captured artifacts pass through regex-based credential scrubbers removing all tokens matching `*KEY*`, `*TOKEN*`, `*SECRET*`, or `*AUTH*`.
3. **Evidence Attestation**: Successful two-VM runs produce an attestation record marked `_ge_evidence_authority = "batch_attested"`, ensuring verification integrity cannot be forged.
4. **The VM's identity is the runner's alone (454)**: every Batch job starts with a host rule,
   `METADATA_GUARD` in `gcp_batch/client.py`, that drops a bridged container's TCP to the
   metadata address (`169.254.169.254`), port 53 excepted because the VM's DNS answers there.
   Agent and grader containers are bridged, so they cannot fetch the VM's access token. The
   runner container runs with `--network host`, which `DOCKER-USER` does not filter, so it keeps
   the token for its own uploads. The guard retries for 30 seconds until dockerd has made the
   chain, checks before it inserts so a task retry adds no second rule, and fails the task
   before any agent starts if it never can. It holds no shell variable, because Batch
   substitutes them before the shell runs. It assumes a bridged, unprivileged container: task
   Compose may set only permitted keys and in-directory paths, with no per-dataset exception,
   so `privileged`, `pid: host`, `devices`, any `cap_add` outside Docker's default set, any
   `security_opt` but `no-new-privileges` and any host path outside the task directory (the
   Docker socket included) are refused; the platform's own log and artifact folders are allowed
   (`compose_networks.py`, ticket 456). Since 2026-10-02 task networking may stay on bridges the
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
5. **A VM token cannot delete or alter a stored run tree under `sha256/`; `jobs/` is mutable shared scratch (454)**: `infra/gcpbatch/main.tf` grants the
   runner identity `objectViewer` on the bucket, `objectCreator` only under `sha256/` (trees are
   uploaded with `if_generation_match=0`, never overwritten) and `objectAdmin` only under `jobs/`,
   the live scratch it does rewrite (`live/harbor.log.tail`, `live/<trial>/meta.json`,
   `done.json`). Reading is unconditional because GCS evaluates `objects.list` on the bucket, and
   `LiveRelayPush._highest_sequence` lists `jobs/<job>/<phase>/live/<trial>/batches/` to resume
   after a preemption: a prefix-conditioned viewer was probed and refused every list with 403.
   `jobs/` is shared scratch: one runner identity serves every VM, so IAM cannot keep one job's
   token out of another job's `jobs/` objects; invariant 4 is what keeps that token with the
   runner. `test_run_bucket_access.py` fails if an unconditional runner grant can delete, if a
   conditional one is not built from the prefix table, or if any prefix but `jobs/` carries a
   role that can delete. The bucket declares a 90-day soft-delete window, so an object deleted
   or overwritten by anything stays recoverable.

   No automatic or age-based rule deletes anything here (453) -- the one caller that deletes is
   an admin's explicit purge of a failed/cancelled run (ticket 455,
   `ge_api.services.run_purge._purge_bucket`), and it stays inside this same shape: it calls
   `NamedObjectStore.delete_prefix(f"jobs/{job_id}/")` through a `LiveRelayStore`, the mutable
   `jobs/` scratch this invariant already grants `objectAdmin` on, and it never touches
   `sha256/`. `ObjectStorage` (the `sha256/`-addressed content store) has no delete method at
   all, so a purge cannot remove a phase tree's manifest or file blobs, shared with another
   job's tree or not.

## Per-task source builds (GE-265)

For `[metadata.ge] image_policy = "on_demand"`, each phase builds its recipe
closure locally using an isolated BuildKit builder. The grader rebuilds any agent
image dependency from source on the grader VM; task images are neither pushed to a
registry nor transferred from the agent VM. This policy does not bake task images
into boot disks or export a persistent build cache.

The nullable `runtime_image_policy` index is populated during ingestion/backfill.
Deploy migration `265a1b2c3d4e` before launching opted-in tasks; since 2026-09-23
`PhaseManifest.source_build_protocol = 3` reaches the VM in the job's own ge-core
wheel rather than the image. Local Docker tests establish build,
trial isolation, cancellation, timeout, and cleanup behavior; actual Terminal Bench
2 then 4 cloud runs remain separate acceptance work.

## Shared runtime Compose validation (232 follow-up)

Both Batch providers use `SourceDockerEnvironment` for Harbor startup. It now
checks task-authored Compose and extra overlays before starting or building:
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
`!!binary`, `!!set`, `!!omap` and `!!pairs` values refuse, so the caps count everything the checks read. Parsing itself stops at 50,000 YAML nodes.
An `extra_hosts` host must be a plain hostname (letters, digits, `.`, `_`, `-`), because Docker
writes it into `/etc/hosts` as given, line breaks included.
GCP admission, separate phase VMs, artifact handoff and credential channels are
unchanged by that change.

The direct-runtime tests exercise prebuilt and on-demand tasks without launching
cloud VMs. They do not prove GCP BuildKit metadata isolation; the separate
source-build correction was merged through
[PR #298](https://github.com/davidbzyk/general-environments/pull/298).

## Immutable source dependencies (GE-265B)

Both phase manifests retain the same approved dependency set and task archive
identity. The grader verifies that contract and rebuilds its local source
closure; generated task OCI images are not transferred between VMs.
See [source image approval](../../docs/source-image-approval.md) for the metadata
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
not depend on metadata. A phase outside GCP refreshes repository pull tokens through a private
expiring file owned by the trusted phase process (`source_token_channel.py`); only the retired
AWS Batch lane used it.
Only approved dependencies at the bootstrap registry origin enable this channel.
Every recipe/import validates its host and expiry before copying the token into
the private Docker config. Renewal failure cancels Harbor and fails the phase;
all exit paths remove the file outside uploaded artifacts. Shared, scratch and
public-only tasks create no channel. Local authentication remains unchanged.


## Runner image and per-job code (2026-09-23)

Every phase's Batch job runs the toolchain image's bootstrap, which installs the
launching worker's ge-core wheels from the batch bucket's CAS before
`ge_core.gcp_batch.runner` starts. `_create` ships them (`_code_env`) and puts
`GE_CODE_STORE`/`GE_CODE_WHEELS` in the job's plain environment beside
`GE_RUNNER_IMAGE`. `_runner_image` refuses, at submit and at every phase, an image
whose toolchain contract differs or that has none (`runner_image_stale`), and one whose
OCI entrypoint starts another provider's runner (`runner_image_wrong_provider`, read by
`RegistryImageResolver.entrypoint_for` against `GCP_RUNNER_MODULE`); the
manifest-schema label check (187) and the rebuild queue are gone. On 2026-09-30 an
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
is read by its repository path alone. Every launch HEADs a configured digest pin uncached (`RegistryImageResolver.confirm`): a
404 is refused by name, naming the setting to repoint (the runner or the egress sidecar image),
and any other fault fails open like a tag lookup, so a cached label read never hides a deleted
build. A queued job's digest was `:main` at launch, so only ten rebuilds within its placement
budget could age it out; the KEEP rule's note in `main.tf` records why that cannot happen.

## Live publication from the agent VM (414)

The agent-phase VM no longer waits silently for Harbor to exit. `run_phase`
starts `VmLivePublication` (`ge_core.live.vm`) beside the Harbor process: each
tick (default one second) runs the docker lane's `TrialWatcher` over the job
directory, writing every trial's `.ge-live/` exactly as the worker does, then
`LiveRelayPush` mirrors what changed to `jobs/<job>/agent/live/` in the named
object store: one object per durable step batch, `meta.json` on change and a
bounded `harbor.log.tail`. The first pushed batch opens on the task instruction
(`test_the_agent_vm_pushes_a_stream_that_opens_on_the_task_instruction`; the rule
lives in the publisher, see the worker-loop runbook). A failed tick is logged and
never ends the phase or the loop
(`test_a_failing_tick_does_not_end_the_publication_loop`). The
scrubber comes from the VM's own secret payload, the VM never seals (the API
builds the final document when the stream closes, below), and the grader
phase publishes nothing. Since 2026-09-23 the live modules and projectors reach
the VM in the ge-core wheel the worker ships with the job, so a VM publishes with
the launching worker's own live code; no image rebuild is involved.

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
`test_a_viewer_past_a_retried_vms_steps_is_reset_and_shown_the_retry`). Because the VM
never seals, the stream's final document is the trial's slice of the shipped
tree, scrubbed by the API with the job's captured credentials
(`trial_stream.relay_final_trajectory`); the database supplies the trial id and
the terminal state. The worker's `LiveRelayPull`, its rotation cursor and
`stash_live_state` are deleted, and with them the refusal that failed six
succeeded runs on 2026-09-18 (`unexpected files under <tree>`).

Since SN-U11 (2026-10-01) the worker holds no phase tree. `GcpBatchRunner.phase_tree(handle)`
returns a path inside a `batch_evidence.PhaseTree`, one `ManifestTree` over the agent and grader
manifests the handle names (`<job_id>/agent/...`, `<job_id>/grader/...`, plus
`<job_id>/handle.json`), sliced by `ingest_slice`: a trial's `artifacts/` file over
`INGEST_ARTIFACT_MAX_BYTES` (8 MiB; a 1.4 GB `apex_final.tar.gz`) stays in the bucket, where
the API serves it. Its files are `task_tree.LazyFiles`, fetched through the verifying reader
only when a parser reads one, refused before any transfer above `INGEST_READ_MAX_BYTES`
(64 MiB, `FileTooLarge`, which readers treat as unreadable; a streamed `open("rb")` too, so a
larger verifier stdout reads as absent, `test_a_streamed_over_cap_file_is_refused_before_any_transfer`), and held in an LRU of
`INGEST_KEEP_BYTES`; a stored object whose bytes do not match its digest raises
`StoredTreeCorrupt` and aborts the ingest
(`test_a_corrupt_stored_file_aborts_ingest_rather_than_reading_as_missing`). `attested_tree`
on a stored phase is true when the digest the VM reported names that manifest, and a manifest
the handle does not name is refused (`test_a_shipped_tree_is_attested_without_the_large_outputs`,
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
short transaction so it never waits on the job row the worker holds `FOR UPDATE` (the
table has no foreign key for that reason). That second connection is why
`ge_worker.main.database_settings` lets the pool overflow to two per running VM
(`test_every_running_vms_poll_gets_its_handle_connection`). Any replica rehydrates a job from that row
(`test_a_replica_adopts_a_submit_that_crashed_before_the_worker_committed`), and the
per-phase payload `provider_metadata` reports is derived from the handle, so no
`batch-phases.json` is kept. A handle a pre-SN-U10 worker left on the VM disk is copied
into its row on first read (`test_a_handle_a_previous_worker_left_on_disk_moves_into_its_row`);
that read is removed only after a deploy has run it, because a disk handle written just
before the restart can be newer than the committed `external_ref`. `load_phase_tree` places
the row's handle at the tree's `<job_id>/handle.json`, which `batch_evidence.batch_job_dir`
recognises a batch tree by (`test_ingest_recognises_the_tree_the_runner_itself_materialised`);
nothing is written to the worker's disk.

## The batch bucket is the record (453)

Since 449 the shipped tree in the bucket is the only copy of a finished run's folder, and
since SN-U11 the worker never extracts one. `infra/gcpbatch/main.tf` therefore gives the bucket
no lifecycle rule: the 14-day delete it carried from ticket 121, when the worker's disk was
the record, removed 1,052 objects of 5 to 6 Sep runs on 2026-09-20 before it was cleared.
`test_run_bucket_retention.py` fails if the lane's Terraform gives the run bucket a rule
that deletes objects.

## Hosted deployments launch only on this lane (2026-09-25)

`RunnerSettings.allowed_lanes` (`GE_RUNNER__ALLOWED_LANES`, unset means every lane) names the lanes a deployment launches trials on; the hosted VM sets `["gcpbatch","ec2"]`. `RunnerSettings.lane_refusal` returns the reason every refusal uses. `POST /jobs` refuses after `resolve_sandbox` picks the lane. `POST /run-groups` refuses before any lane probe. `lane_readiness` reports the lane not ready with the same reason, so the launch form shows it.

The same retries, and run-group operator retries, ask `lane_refusal` about the lane they clone, and the Temporal dispatcher's start pass leaves a row on a lane the allowlist leaves out unowned (and Studio admission never claims it), so a docker job queued by any path never runs on a gcpbatch-only VM.
