---
type: architecture
title: "Dataset Loading Pipeline Architecture"
description: "End-to-end path a converted Harbor bundle takes from the conversion lanes' completion feed through admission, the app-facing catalog, and the Temporal publish workflow into the platform and its trial workers."
resource: "services/orchestrator/src/ge_orchestrator/dataset_workflow.py"
tags:
  - architecture
  - dataset-loading
  - admission
  - catalog
  - temporal
  - worker-queue
  - gcp-batch
status: stable
covers:
  - "infra/control-plane/dev/protected_evidence.tf"
  - "services/api/src/ge_api/services/run_outputs.py"
  - "services/api/src/ge_api/deps.py"
sources:
  - resource: "services/api/src/ge_api/services/cli_evidence_storage.py"
  - resource: "services/api/src/ge_api/services/cli_evidence_policy.py"
  - resource: "services/orchestrator/src/ge_orchestrator/dataset_workflow.py"
  - resource: "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
  - resource: "services/orchestrator/src/ge_orchestrator/dataset_predecessor.py"
  - resource: "services/api/src/ge_api/services/dataset_source_metadata.py"
  - resource: "packages/ge-core/src/ge_core/publish_progress.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "services/api/src/ge_api/services/dataset_catalog.py"
  - resource: "services/api/src/ge_api/services/dataset_admission.py"
  - resource: "services/api/src/ge_api/services/harbor_dataset_curate.py"
  - resource: "services/api/src/ge_api/services/fs_clock.py"
  - resource: "services/api/src/ge_api/services/dataset_pipelines.py"
  - resource: "services/api/src/ge_api/services/cli_run_import.py"
  - resource: "services/api/src/ge_api/services/cli_run_artifacts.py"
  - resource: "services/api/src/ge_api/services/results.py"
  - resource: "packages/ge-core/src/ge_core/harbor/reward_dimensions.py"
  - resource: "services/api/src/ge_api/services/cli_run_artifact_storage.py"
  - resource: "services/api/src/ge_api/services/trial_artifacts.py"
  - resource: "services/api/src/ge_api/services/trial_stream.py"
  - resource: "services/api/src/ge_api/services/run_outputs.py"
  - resource: "services/api/src/ge_api/routers/trials.py"
  - resource: "services/api/src/ge_api/routers/dataset_pipelines.py"
  - resource: "services/api/src/ge_api/db/tables/dataset_pipelines.py"
  - resource: "services/api/src/ge_api/cli.py"
  - resource: "packages/ge-core/src/ge_core/dataset_pipeline.py"
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "packages/ge-core/src/ge_core/ports/runner.py"
  - resource: "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - resource: "services/worker/src/ge_worker/main.py"
  - resource: "services/worker/src/ge_worker/service.py"
  - resource: "services/worker/src/ge_worker/ingest.py"
  - resource: "https://github.com/davidbzyk/plugins/blob/main/plugins/harbor-portfolio/scripts/hp_emit_completed.py"
  - resource: "https://github.com/davidbzyk/harbor-workspace/blob/main/bin/build-admission-receipt"
  - resource: "https://github.com/davidbzyk/harbor-workspace/blob/main/bin/harbor-catalog"
  - resource: "https://github.com/davidbzyk/harbor-workspace/blob/main/docs/inventory/COMPLETED-FEED.md"
  - resource: "https://github.com/davidbzyk/harbor-workspace/blob/main/docs/specs/loader-interface.md"
generated:
  by: "claude/retire-ec2-lane"
  at: "2026-10-07T20:57:02Z"
verified:
  - by: "codex/benchmark-grading-request-budget"
    at: "2026-10-12T15:46:01Z"
    details: "Grading reads share report and companion byte/count limits with bounded companion concurrency; native task views hide undeclared weights."
    method: "Dependency-only: searched grading, artifact and output references against the request budget and related note diffs; no full pipeline, workflow or hosted execution audit."
    status: unknown
  - by: "codex/benchmark-grading-catalog-review"
    at: "2026-10-12T15:37:00Z"
    details: "Grading-detail requests discover registered reports without expanding unrelated output archives."
    method: "Dependency-only: searched retained grading and output collection passages against the grading-only catalog reader; no full pipeline or hosted execution audit."
    status: unknown
  - by: "codex/benchmark-grading-evidence"
    at: "2026-10-12T13:44:03Z"
    details: "The grading-details read endpoint uses existing retained artifact resolution; snapshot retention and import authority are unchanged."
    method: "Dependency-only: searched grading, verifier, rubric and criterion passages and read the retained snapshot section; no full pipeline audit."
    status: unknown
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/upload-targets-lock"
    at: "2026-10-12T11:52:41Z"
    details: "Attestation only (target reads, 2026-10-12): deps.py, which this note lists as a source, gains target_slot and a shared _hold_slot (upload_slot keeps its behaviour); nothing this note describes changed."
    method: "Searched the note for upload_slot, UploadSlot, target_slot, target read, upload session, /targets and deps.py; the hits are the source list and unrelated uses of signed. The rest of the note was not re-read."
    status: pass
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:45:29Z"
    details: "Attestation only (task storage unreachable, 2026-10-12): routers/trials.py's trial detail also catches TaskStorageUnreachable from the regrade eligibility read and keeps marking it temporarily unavailable; nothing this note describes changes. Earlier: Timeout scores zero (2026-10-10): the CLI timeout paragraph says a rewardless agent timeout is read as a graded 0 at ingest, in import status and replay, and in analyzer selection, while the protected numeric-grading-v1 projection still refuses it. Earlier: Attestation only (repo imports, 2026-10-10): deps.py adds the repository import starter (get_repo_import_starter) and moves github_app_config to services/repo_sources.py; nothing this note describes changed. Earlier: Attestation only (repo sources, 2026-10-10): deps.py adds the GitHub App dependency (get_github_app, github_app_config); settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Timeout step grading review (2026-10-07): scoped timeout-import passage read against shared reward dimension collection, ingestion and protected grade validation; named, duplicate, unnamed and malformed step regressions pass. No full architecture audit. Earlier: Merge with main (2026-10-07): retained both branches' scoped verification histories; the note body merged without conflicts. Earlier: Timeout replay counters (2026-10-07): real-agent and analyzer replay use retained submission status for counters, preserving cancelled counters under both evidence policies. Earlier: Timeout analyzer selection (2026-10-07): failed-attempt timeout checks precede newest-analyzer selection; an older valid analyzer remains eligible. Earlier: CLI timeout replay (2026-10-07): completed graded timeouts clear stored failure fields when a failed imported run or analyzer becomes succeeded; cancelled imports retain their status and fields. Earlier: Graded agent timeouts (2026-10-07): completed, error-free grading keeps earned rewards while clearing the effective timeout error in real-agent and analyzer imports; existing evidence and model-call checks still apply. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; deps.py gained get_workos_users, a WorkOS user-lookup dependency only the profile email sync uses. Earlier: Transcript retention follow-up (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion.delete_owned_runs and trials._stored_trial_projection. Owner and public-reader HTTP regressions fail before the fix and pass afterward, including a stale cached row; 48 projection and deletion cases and the combined 592-test batch pass. No whole-note or deployment verification. Earlier: Analysis lane check (2026-10-05): the bundle-cache section says the analyze route and its readiness refuse where the deployment allows no local lane. Earlier: EC2 lane retired (2026-10-05): the runner diagram, the Runners bullet and the job-submit example drop Ec2HarborRunner and ec2."
    method: "Searched the body for trials.py, regrade and grading_retry; the hits are the grading-retry wrapper and _shipped_closing_events, neither of which reads regrade eligibility. Earlier: Timeout scores zero (2026-10-10): read that sentence against _status and the two replay checks in cli_run_import.py, _scored_result, _newest_non_errored_candidate and _validate_completed_grade in cli_run_artifacts.py, and their tests; the rest of the note was not re-read. Earlier: Repo imports (2026-10-10): searched the body for deps.py, app.state injection, dependencies and GitHub; no claim names what changed. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Compared the three frontmatter versions and preserved each branch's additions. The note body was not re-verified. Earlier: Timeout replay counters (2026-10-07): read only the retained CLI evidence paragraph against cli_run_import._ingest_run, _ingest_analysis and _set_one_trial_stats; four role/policy cancellation regressions failed before and passed after. All 84 import tests passed. No whole-note or deployment verification. Earlier: Timeout analyzer selection (2026-10-07): read only the retained CLI evidence paragraph against cli_run_artifacts._newest_non_errored_candidate and _completed_grade_attempt_failure; no-call selection regressions failed before and passed after. The combined 417-case focused suite passed. No whole-note or deployment verification. Earlier: CLI timeout replay (2026-10-07): read only the retained CLI evidence paragraph against cli_run_import._ingest_run and _ingest_analysis; stale failure-field regressions failed before and passed after, including analyzer cancellation controls and both evidence policies. The 75-test import suite passed. No whole-note or deployment verification. Earlier: Graded agent timeouts (2026-10-07): read only the retained CLI evidence section against cli_run_artifacts._validate_completed_grade, _newest_non_errored_candidate, cli_run_import._plan and _status; the protected import and analyzer timeout regressions failed before and passed after. No whole-note or deployment verification. Earlier: User profiles (2026-10-07): Attestation only: searched the note for WorkOS, deps.py and profile; it names deps.py only in its covers list. The body was not otherwise re-read. Earlier: Transcript retention follow-up (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion.delete_owned_runs and trials._stored_trial_projection. Owner and public-reader HTTP regressions fail before the fix and pass afterward, including a stale cached row; 48 projection and deletion cases and the combined 592-test batch pass. No whole-note or deployment verification. Earlier: Analysis lane check (2026-10-05): read against routers/trials.py (_analysis_lane, analyze_trial, get_trial_analysis_readiness); test_analysis_is_refused_on_a_deployment_without_its_lane failed before (readiness said runnable, the launch stored a docker job) and passes after. Earlier: EC2 lane retired (2026-10-05): read against adapters/factory.py build_services (docker default plus the gcpbatch runner) and schemas.SandboxSelection.provider_is_a_registered_lane (docker, gcpbatch). Earlier: README pin relaxed (2026-10-05): rewrote the license_evidence paragraph, read against dataset_admission._validate_license_evidence and harbor_dataset_curate._check_license_evidence. Earlier: Per-dataset failure containment (2026-10-04): added one sentence to the cli-runs attribution paragraph, read against cli._run_cli_runs apply_one and the plan loop. Earlier: Attach-by-name (2026-10-03): rewrote the attribution paragraph in the CLI run import section, read against cli_run_import.resolve_canonical_target, _published_task_by_name and _plan and the cli_job_imports columns. Earlier: Legacy analyzer proofs (2026-10-03, review fixes): rewrote the legacy-analyzer paragraph after the selected-trials rules, read against cli_run_artifacts._embedded_analysis_cores, _heredoc_analysis_content and _viewed_analysis_content and their tests (a heredoc proof needs a successful execution result, a read-back must match Total Bytes, and every recognized write replaces earlier proofs). Earlier (task-byte-limit-setting): Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no claim here names. Earlier (task-byte-limit-setting): Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py and deps.py only stop passing cli_home_root to the catalog service; no loading claim moves. Earlier (claude/okf-sweep): OKF sweep (2026-10-02): read the long-horizon paragraph, runner bullet, publish row and job-submit command against packages/ge-core/src/ge_core/harbor/continuation.py, services/api/src/ge_api/services/dataset_admission.py, adapters/ec2_lane.py, run_group_lanes.py, cli.py, ports/identity.py and services/orchestrator/src/ge_orchestrator/dataset_activities.py. Earlier (claude/gcp-batch-into-cas): U9 (2026-10-02): read against handle.tree_location and GcpBatchHandle.trees, manifest.tree_cas, gcp_batch/runner.run_phase (tree_cas writes, legacy source fallback), GcpBatchRunner._tree_store/_code_env/_materialise_digest, factory tree_cas, job_logs.phase_storage, content_store_sweep.configured_content_stores, infra/gcpbatch runner_cas_trees/worker_cas_trees/worker_cas_read; -cas versioning and lifecycle read live; test_gcp_batch_trees.py, the two run_phase tree tests, test_phase_trees_open_where_the_handle_says, test_the_batch_bucket_leaves_the_sweep_once_its_trees_are_migrated and cas_trees.tftest.hcl red then green. Earlier: OKF sweep (2026-10-02): read the long-horizon paragraph, runner bullet, publish row and job-submit command against packages/ge-core/src/ge_core/harbor/continuation.py, services/api/src/ge_api/services/dataset_admission.py, adapters/ec2_lane.py, run_group_lanes.py, cli.py, ports/identity.py and services/orchestrator/src/ge_orchestrator/dataset_activities.py. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py and deps.py only stop passing cli_home_root to the catalog service; no loading claim moves."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "Attestation only (in-app plugins, 2026-10-11): no text changes; the default worker kinds gain plugin_run. Earlier: Timeout scores zero (2026-10-10): the CLI timeout paragraph says a rewardless agent timeout is read as a graded 0 at ingest, in import status and replay, and in analyzer selection, while the protected numeric-grading-v1 projection still refuses it. Earlier: Attestation only (repo imports, 2026-10-10): deps.py adds the repository import starter (get_repo_import_starter) and moves github_app_config to services/repo_sources.py; nothing this note describes changed. Earlier: Attestation only (repo sources, 2026-10-10): deps.py adds the GitHub App dependency (get_github_app, github_app_config); settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Timeout step grading review (2026-10-07): scoped timeout-import passage read against shared reward dimension collection, ingestion and protected grade validation; named, duplicate, unnamed and malformed step regressions pass. No full architecture audit. Earlier: Merge with main (2026-10-07): retained both branches' scoped verification histories; the note body merged without conflicts. Earlier: Timeout replay counters (2026-10-07): real-agent and analyzer replay use retained submission status for counters, preserving cancelled counters under both evidence policies. Earlier: Timeout analyzer selection (2026-10-07): failed-attempt timeout checks precede newest-analyzer selection; an older valid analyzer remains eligible. Earlier: CLI timeout replay (2026-10-07): completed graded timeouts clear stored failure fields when a failed imported run or analyzer becomes succeeded; cancelled imports retain their status and fields. Earlier: Graded agent timeouts (2026-10-07): completed, error-free grading keeps earned rewards while clearing the effective timeout error in real-agent and analyzer imports; existing evidence and model-call checks still apply. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; deps.py gained get_workos_users, a WorkOS user-lookup dependency only the profile email sync uses. Earlier: Transcript retention follow-up (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion.delete_owned_runs and trials._stored_trial_projection. Owner and public-reader HTTP regressions fail before the fix and pass afterward, including a stale cached row; 48 projection and deletion cases and the combined 592-test batch pass. No whole-note or deployment verification. Earlier: Analysis lane check (2026-10-05): the bundle-cache section says the analyze route and its readiness refuse where the deployment allows no local lane. Earlier: EC2 lane retired (2026-10-05): the runner diagram, the Runners bullet and the job-submit example drop Ec2HarborRunner and ec2."
    method: "Searched for kinds, analysis and plugin; the admission line names the worker's kinds generically and the analyzer passages describe paired analyzer imports, which this diff leaves alone. Not re-read otherwise. Earlier: Timeout scores zero (2026-10-10): read that sentence against _status and the two replay checks in cli_run_import.py, _scored_result, _newest_non_errored_candidate and _validate_completed_grade in cli_run_artifacts.py, and their tests; the rest of the note was not re-read. Earlier: Repo imports (2026-10-10): searched the body for deps.py, app.state injection, dependencies and GitHub; no claim names what changed. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Compared the three frontmatter versions and preserved each branch's additions. The note body was not re-verified. Earlier: Timeout replay counters (2026-10-07): read only the retained CLI evidence paragraph against cli_run_import._ingest_run, _ingest_analysis and _set_one_trial_stats; four role/policy cancellation regressions failed before and passed after. All 84 import tests passed. No whole-note or deployment verification. Earlier: Timeout analyzer selection (2026-10-07): read only the retained CLI evidence paragraph against cli_run_artifacts._newest_non_errored_candidate and _completed_grade_attempt_failure; no-call selection regressions failed before and passed after. The combined 417-case focused suite passed. No whole-note or deployment verification. Earlier: CLI timeout replay (2026-10-07): read only the retained CLI evidence paragraph against cli_run_import._ingest_run and _ingest_analysis; stale failure-field regressions failed before and passed after, including analyzer cancellation controls and both evidence policies. The 75-test import suite passed. No whole-note or deployment verification. Earlier: Graded agent timeouts (2026-10-07): read only the retained CLI evidence section against cli_run_artifacts._validate_completed_grade, _newest_non_errored_candidate, cli_run_import._plan and _status; the protected import and analyzer timeout regressions failed before and passed after. No whole-note or deployment verification. Earlier: User profiles (2026-10-07): Attestation only: searched the note for WorkOS, deps.py and profile; it names deps.py only in its covers list. The body was not otherwise re-read. Earlier: Transcript retention follow-up (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion.delete_owned_runs and trials._stored_trial_projection. Owner and public-reader HTTP regressions fail before the fix and pass afterward, including a stale cached row; 48 projection and deletion cases and the combined 592-test batch pass. No whole-note or deployment verification. Earlier: Analysis lane check (2026-10-05): read against routers/trials.py (_analysis_lane, analyze_trial, get_trial_analysis_readiness); test_analysis_is_refused_on_a_deployment_without_its_lane failed before (readiness said runnable, the launch stored a docker job) and passes after. Earlier: EC2 lane retired (2026-10-05): read against adapters/factory.py build_services (docker default plus the gcpbatch runner) and schemas.SandboxSelection.provider_is_a_registered_lane (docker, gcpbatch). Earlier: README pin relaxed (2026-10-05): rewrote the license_evidence paragraph, read against dataset_admission._validate_license_evidence and harbor_dataset_curate._check_license_evidence. Earlier: Per-dataset failure containment (2026-10-04): added one sentence to the cli-runs attribution paragraph, read against cli._run_cli_runs apply_one and the plan loop. Earlier: Attach-by-name (2026-10-03): rewrote the attribution paragraph in the CLI run import section, read against cli_run_import.resolve_canonical_target, _published_task_by_name and _plan and the cli_job_imports columns. Earlier: Legacy analyzer proofs (2026-10-03, review fixes): rewrote the legacy-analyzer paragraph after the selected-trials rules, read against cli_run_artifacts._embedded_analysis_cores, _heredoc_analysis_content and _viewed_analysis_content and their tests (a heredoc proof needs a successful execution result, a read-back must match Total Bytes, and every recognized write replaces earlier proofs). Earlier (task-byte-limit-setting): Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's only change is the version window, which no claim here names. Earlier (task-byte-limit-setting): Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py and deps.py only stop passing cli_home_root to the catalog service; no loading claim moves. Earlier (claude/okf-sweep): OKF sweep (2026-10-02): read the long-horizon paragraph, runner bullet, publish row and job-submit command against packages/ge-core/src/ge_core/harbor/continuation.py, services/api/src/ge_api/services/dataset_admission.py, adapters/ec2_lane.py, run_group_lanes.py, cli.py, ports/identity.py and services/orchestrator/src/ge_orchestrator/dataset_activities.py. Earlier (claude/gcp-batch-into-cas): U9 (2026-10-02): read against handle.tree_location and GcpBatchHandle.trees, manifest.tree_cas, gcp_batch/runner.run_phase (tree_cas writes, legacy source fallback), GcpBatchRunner._tree_store/_code_env/_materialise_digest, factory tree_cas, job_logs.phase_storage, content_store_sweep.configured_content_stores, infra/gcpbatch runner_cas_trees/worker_cas_trees/worker_cas_read; -cas versioning and lifecycle read live; test_gcp_batch_trees.py, the two run_phase tree tests, test_phase_trees_open_where_the_handle_says, test_the_batch_bucket_leaves_the_sweep_once_its_trees_are_migrated and cas_trees.tftest.hcl red then green. Earlier: OKF sweep (2026-10-02): read the long-horizon paragraph, runner bullet, publish row and job-submit command against packages/ge-core/src/ge_core/harbor/continuation.py, services/api/src/ge_api/services/dataset_admission.py, adapters/ec2_lane.py, run_group_lanes.py, cli.py, ports/identity.py and services/orchestrator/src/ge_orchestrator/dataset_activities.py. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py and deps.py only stop passing cli_home_root to the catalog service; no loading claim moves."
    status: pass
stale_after: "2027-03-02T00:00:00Z"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/content-addressed-storage.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/runbooks/worker-loop.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
supersedes: []
timestamp: "2026-10-12T11:52:41.150626+00:00"
---

# Dataset Loading Pipeline Architecture

## Executive Overview

Loading is everything that happens *after* a bundle has been converted and gated on the build box and *before* a trial can run against it on the platform. It spans two repositories: the datasets workspace (`/mnt/HDD14TB/datasets`, remote `davidbzyk/harbor-workspace`, with the bundle tree under `harbor-datasets/`) produces three file-based signals, and `general-environments` consumes exactly one of them, the catalog, through a fail-closed Temporal workflow. The seam is the local filesystem on the build box, not git: the API setting `dataset_catalog_root` points straight at `~/HDD14TB/datasets/harbor-datasets`, and bundles reach GCS from that tree. Git is a replayable structural record only.

```
   DATASETS WORKSPACE (build box, file-based signals)
   ============================================================================
   conversion lane ──gate passes──> hp_emit_completed.py
                                          │ appends one line per (slug, hp_verify)
                                          v
                              docs/inventory/completed.jsonl      [Stage 1: feed]
                                          │ read as nop/oracle attestation
                                          v
   portfolio.toml + dataset.toml + task-index.json + verification.json
                  ──> bin/build-admission-receipt ──> <bundle>/admission.json
                                          │            + <bundle>/_work/…        [Stage 2: admission]
                                          v
   every bundle ──> bin/harbor-catalog build ──> harbor-datasets/catalog.json
                                                 + <bundle>/task-index.json   [Stage 3: catalog]
   ============================================================================
                                          │ dataset_catalog_root (local path)
                                          v
   GENERAL ENVIRONMENTS (platform)
   ============================================================================
   POST /dataset-pipelines/sync  ──> DatasetPipelineDefinition rows (+ blockers)   [Stage 4: sync]
   POST /dataset-pipelines/{id}/runs ──> Temporal DatasetPublishWorkflow
        prepare -> convert -> curate -> publish -> verify -> replay -> cleanup     [Stage 5: publish]
        envelope: ~/HDD14TB/envelopes/<run_id>/ ; bytes -> CAS ; rows -> Postgres
                                          │
                                          v
   ge_worker: submit -> queue -> run via JobRunner -> poll -> ingest -> ack        [Stage 6: trials]
        LocalHarborRunner (docker) | GcpBatchRunner (general-envs-poc-20260824)
   ============================================================================
```

## Stage 1: Completion Feed (`docs/inventory/completed.jsonl`)

The feed is the append-only, local-filesystem signal that a bundle passed its hp_verify gate. It is written by `hp_emit_completed.py` in the `harbor-portfolio` plugin (`~/Projects/plugins/plugins/harbor-portfolio/scripts/`), which conversion and finisher lanes call immediately after their commit; `hp_finish.py` appends the same record as its final step.

- **Record**: `{"slug","hp_verify","nop","oracle","task_count","commit","ts","bundle_path"}`, keys sorted, one JSON object per line. `bundle_path` is `harbor-datasets/<slug>` relative to the workspace root. A bundle whose nop contract is an expected verifier exception must additionally preserve the validated `allowed_exception` policy and per-trial outcomes described in Stage 2; the strings `nop: "passed"` and `oracle: "passed"` remain the loadability summary rather than replacing that evidence.
- **Idempotency key**: `(slug, hp_verify)`. Re-emitting the same pass is a no-op; a re-gate that changes the bundle appends a *new* line with a new hash, which is the re-ingest signal. The file only grows; consumers tail by byte offset.
- **Hold gate**: a truthy `hold` field in the bundle's `verification.json` blocks emission regardless of nop/oracle status. Emission, not hp_verify, is the choke point for withholding a mechanically sound bundle.
- **Backfill**: `hp_emit_completed.py --backfill` rescans every bundle whose `verification.json` shows `nop == "passed"` and `oracle == "passed"` and emits any missing record using the bundle's last commit sha as the pass identity. Expected-exception nop evidence may produce `passed` only after the producer has checked every scoped trial against the closed policy below.
- **Loadable record**: both `nop` and `oracle` equal `"passed"`. For an expected-exception nop, `passed` additionally requires the exact exception type, an empty answer, no reward file, one result per scoped task, and no task outside the declared scope. The direct (non-backfill) path copies whatever `verification.json` holds, so a consumer must filter on those fields rather than assume every line is loadable. On 2026-09-02 one of the 121 fed slugs carried `oracle: "failed"`.

The platform does **not** tail this file itself. Its only consumer in the loading path is Stage 2, which reads it as the nop/oracle attestation for the admission receipt.

## Stage 2: Admission Receipt (`bin/build-admission-receipt`)

`build-admission-receipt <slug> --domain D --category C [--source-date YYYY-MM-DD]` writes `harbor-datasets/<slug>/admission.json`, the closed receipt the platform's `validate_dataset_admission` later re-checks byte-for-byte. Its inputs are the bundle's `portfolio.toml`, the first `dataset.toml` found under the bundle, `task-index.json`, `verification.json`, `generate.sh`, and the completion feed.

Intermediates are written under `<slug>/_work/`:

| Path | Content |
|---|---|
| `_work/admission-source.jsonl` | One canonical-JSON row per task: `source_task_id`, `name`, `instruction`, `environment_subtype`, `title`, `summary`, `domain`, `category` (+ `source_publication_date`). Declared in the receipt's `source_inventory` with a row count and column list. |
| `_work/conversion-index.jsonl` | One row per task binding source identity to the Harbor task: `instruction_digest` (of the first sorted declared step's `steps/<name>/instruction.md` when `task.toml` declares `[[steps]]`, else of the root `instruction.md`; ordering from `ge_cli_core.harbor.task_instruction`, shared with taxonomy evidence and the live publisher; `parse_bundle` accepts step files only for declared steps), `task_tree_digest` (a digest over every regular file in the task directory; symlinks are refused), an optional `task_tree_manifest_digest` (254-D: the digest of that task's own line in `_work/task-tree-manifests.jsonl`, see below), and the `source_values_digest`. |
| `_work/evidence/nop.json`, `_work/evidence/oracle.json` | Coverage evidence. `status` is `passed` only when every task in `task-index.json` shows that mode passed in `verification.json`, **or** the feed carries an `hp_verify` attestation for the slug with that mode `passed`. `source` records which of the two proved it. An exceptional nop also carries the exact `allowed_exception` object from the receipt plus one closed `trials[]` outcome per scoped task. |
| `_work/evidence/real-agent-NN.json` | Up to ten summaries of real-agent trials taken from `verification.json` `runs[]` entries with `kind == "real_agent"` whose trials have `trajectory_present: true`. |

The receipt's `decision` block is `{"status": "pass" | "blocked", "blockers": [...]}`. Admission requires execution evidence, and the three blocker codes it can emit are:

| Blocker | Condition |
|---|---|
| `execution_evidence:nop_incomplete` | Passing nop coverage of the real-agent tasks not proven |
| `execution_evidence:oracle_incomplete` | Passing oracle coverage of the real-agent tasks not proven |
| `execution_evidence:real_agent_incomplete` | Fewer than three real-agent trial summaries (one for a long-horizon dataset, see below), **or** more than ten, **or** the set of `environment_subtype` values covered by those trials differs from the set present across the bundle's tasks |

A dataset is long-horizon when every task the cited real-agent evidence ran on
carries `[agent] timeout_sec` of at least 8 hours (`LONG_HORIZON_AGENT_TIMEOUT_SEC`
in `packages/ge-core/src/ge_core/harbor/continuation.py`, which `dataset_admission.py` imports, read from that task's `task.toml`); it then needs one to
ten real-agent summaries and a passing report records `long_horizon_real_runs` with the
run count. Other datasets keep three to ten, and gate coverage and environment
subtypes are checked the same way for both.

The default nop contract remains strict numeric success. A dataset may instead
declare `execution_evidence.nop.allowed_exception` with exactly
`{"exception_type": STRING, "scope": "listed_tasks", "task_ids": [...]}`.
The digest-pinned nop document must repeat that object byte-for-value and carry
exactly one trial summary for each listed task:

```json
{
  "answer_bytes": 0,
  "exception_type": "RewardFileNotFoundError",
  "outcome": "expected_exception",
  "reward_present": false,
  "task_id": "scaleai/0103-adv"
}
```

Full admission fails closed if the policy appears only in the evidence, appears
on an oracle, names duplicate or out-of-scope tasks, or if any trial is absent,
has another exception/outcome, has a nonempty answer, or produced a reward.
Catalog sync and CLI-run inventory continue to consume the receipt decision, so
the importer becomes eligible only after full receipt generation validated this
evidence and emitted a passing, digest-pinned receipt. Producers without an
explicit policy keep the existing behavior unchanged.

The default oracle contract remains a `status: "passed"` attestation that the
ordinary semantic oracle earned its required `1.0`. A derivation-only source
that does not ship a complete expert deliverable may instead declare an
explicit calibration under `execution_evidence.oracle.calibration`:

```json
{
  "kind": "derivation_only_semantic_oracle",
  "scope": "listed_tasks",
  "controls": [
    {"task_id": "dra-bench/cost-optimization-dra-001", "expected_reward": 0.75}
  ]
}
```

The digest-pinned oracle document must repeat that object exactly, use the
distinct `status: "calibrated"`, and retain one closed result per listed
control:

```json
{
  "exceptions": 0,
  "reward": 0.75,
  "task_id": "dra-bench/cost-optimization-dra-001"
}
```

The platform accepts calibration only when its server-owned registry contains
the exact catalog dataset ID, output manifest digest, source ID, immutable
source revision, rehashed source-inventory digests, admitted task count,
task-identity digest, an aggregate digest over every admitted task ID and
rederived task-tree digest, and the calibrated controls and rewards. It also
binds a canonical digest of every complete
source-to-task conversion row, so source members cannot be permuted among
otherwise approved task trees. The enclosing admission receipt, complete
conversion index, and control rows must match that approval exactly;
producer-authored identity strings or evidence cannot create or widen an
exception.
The policy lists only the approved sub-perfect controls. The same sampled
oracle document may include additional admitted tasks when their retained
trial rows have zero exceptions and reward exactly `1.0`; those rows remain
under the ordinary oracle contract. Real-agent coverage must be contained in
the union of the approved calibrated controls and those ordinary perfect
controls. A missing row, reward drift, an unapproved sub-perfect row, or real
coverage outside that union fails the complete-oracle check.
Expected rewards must be finite and strictly between zero and one; a perfect
oracle uses the ordinary contract and a zero-reward oracle remains incomplete.
Full admission also rejects an empty or duplicate control scope, a policy that
appears only in the evidence document, a policy/document mismatch, missing or
extra trial fields, any exception, a task outside the admitted inventory, or a
reward that differs from its declared expectation. Omitting the calibration
keeps the ordinary `1.0` contract unchanged. This admission policy does not
alter task verifiers or infer a calibration from failed gate output; an
evidence producer must author the explicit policy and exact retained results.

The remaining receipt sections (`identity`, `source_inventory`, `conversion_contract`, `conversion_index`, `output_inventory`, `product_metadata`) carry digests over the manifest, task index, generator script, and every intermediate above. The platform re-derives each digest during sync and again inside the workflow; any mismatch is a distinct blocker code (see Stage 4).

Full admission maps each manifest task identity `namespace/directory` to one directory under `tasks/`; identities may span several namespaces (cvdp-benchmark uses two), and a path part that is empty, `.` or `..`, an identity of other than two parts, or a directory name shared by two identities is refused as `output_inventory:task_count_mismatch`.

An import limit that an output breaks (`max_tasks`, `max_file_bytes`, `max_task_bytes`, `max_job_bytes`) is reported as `output_inventory:limit_exceeded`, never as a task-count mismatch; the `max_task_bytes` detail names the task and its size in bytes. A full-admission refusal reaches the run as `error_code` (the finding code) plus `error_detail` (its message), which the API and the settings page show. The per-task byte limit defaults to 8 GiB and the operator raises it with `ApiSettings.dataset_max_task_bytes` (`GE_API_DATASET_MAX_TASK_BYTES`, hidden); admission, catalog sync, curation and import (API CLI and orchestrator) all read it through `ImportLimits.from_settings`.

An optional `license_evidence` section (ticket 134) pins zero or more README/LICENSE files as `{path, digest}` pairs so a producer can attest the source license without the platform trusting an unreviewed re-read. The closed schema itself rejects a duplicate declared path and any path not directly under the dataset root or the tasks path (e.g. a nested `docs/LICENSE` fails to parse, same as a schema violation). `_validate_license_evidence` re-hashes each declared path and blocks `license_evidence:missing_file` (unreadable, or the file's identity changed mid-read; a declared README whose digest differs from the pin is not a finding), `license_evidence:shape_mismatch` (a single file over `max_manifest_bytes`, or the declared set's combined size over `max_license_evidence_bytes`), or `license_evidence:digest_mismatch`. Curation binds the same evidence against its own README/LICENSE reads and refuses `license_evidence_mismatch` if a declared path was deleted, or any license file was edited or is undeclared-but-present since admission read it (a README edited after the receipt but before admission is not a finding: admission reports the digest it read, and curation pins to that digest), and likewise when an undeclared README/LICENSE candidate is present but fails to read (an absent candidate is simply skipped). A README marker is a `License: <id>` line written plain, as a heading (`## License: MIT`), or as a list item (`- License: MIT`, the form the bundle READMEs use), or a two-cell `| License | <id> |` table row. The value must be one known SPDX id, optionally one code span or a markdown link, optionally followed by one closed parenthetical source note and a full stop (`CC-BY-4.0 (dataset card).`). The note may use only source-citation words (`upstream`, `dataset`, `card`, `README`, `LICENSE`, `repo` and the like, the closed set `_SOURCE_NOTE_WORDS`) and code spans that are source words themselves or a locator (a path ending in a README/LICENSE evidence file name, or one under a known source host such as `github.com/owner/repo`, with no licence id standing as a word in any of its parts, so `github.com/org/GPL-3.0.txt` is refused); text in another script, a digit, a symbol, punctuation alone or an empty note is not a citation, so a note that qualifies the licence (`CC-BY-4.0 (non-commercial use only)`) or names another (`MIT (or GPL-3.0)`) leaves the marker unresolved, as does a second licence or a sentence after the note. A line inside a fenced code block is an example and never a marker, in any of the three forms. A marker line over 500 characters is not parsed; it counts as a marker whose value cannot be read. A resolved marker beside another marker whose value cannot be read (`- License: MIT` and `- License: Proprietary`, in one README or across the two) is ambiguous, the same as two markers that disagree. Extraction itself is conservative: two README markers that disagree, a README marker that contradicts a LICENSE file, or a LICENSE text matching two license families (an Apache body with a bundled MIT grant) all resolve to `UNKNOWN` rather than a guess; canonical bodies are whitespace-normalized before signature matching so line-wrapped grants still match. A receipt that omits `license_evidence`, or declares it empty, is the safe default: curation records `license_expression: "UNKNOWN"` and never reads README/LICENSE at all; extraction runs only when the receipt declares at least one file. A dataset published as UNKNOWN may later be republished once with real license evidence -- `_classify_license_diff` judges the incoming manifest against the publication row's own `license_expression` (not the stored manifest's) and accepts an UNKNOWN-to-known backfill as an in-place update of `license_expression`/`license_source` only (`license_metadata_updated`) when every other manifest field is byte-identical (a stored manifest with no `source_published_at` also matches an incoming one that carries it, as a duplicate that leaves the row's date as the 20261103 migration set it, but only when the row holds a date; a row still without one is `identity_conflict`). `manifest_digest` is never rewritten -- `run_groups.py` folds it into cohort identity, so rewriting it would split a benchmark's runs -- and a resubmission carrying the license the row already holds is a duplicate no-op. A known-to-known relicensing is still `identity_conflict`. The same path fills a publication whose unchanged README the extractor only later learned to read: a new pipeline run curates into its own envelope (the envelope directory is the run id) and publishes through this classification. Such a run still classifies before it publishes, so it re-classifies every task the durable taxonomy cache does not already hold, and a bundle whose `dataset.toml` has changed since publication is refused `identity_conflict` after that spend; the licence refresh below is the way to fill a licence, not a pipeline run. The publish transaction re-classifies under its own lock even on the normal (non-precheck-matched) path, so a backfill another transaction lands between precheck and that lock still updates in place rather than colliding on a fresh insert.

### Licence refresh (`ge-ingest dataset-license-refresh`)

A licence describes the benchmark, not a task or a version, so filling one in needs no pipeline run. `dataset-license-refresh` reads each registered bundle's README/LICENSE candidates (the same paths curation reads, through the same `extract_license`) and compares the result with every publication whose `name` is the definition's `catalog_dataset_id`, all versions alike. It prints one line per publication: the action, `name@version`, `old -> new`, the `license_source`, and `path@sha256` for every file it read, by catalog-relative path, across every registered bundle of the dataset. It is a dry run by default and opens its transaction `READ ONLY`; `--apply` writes `license_expression` and `license_source` on the rows reported `update` and nothing else: no prepare, curate, classify, publish or verify, no model call, no new version, and `manifest_digest`, task rows, taxonomy, runs and import attempts untouched. `--dataset NAME` (repeatable) limits it to named publications; a name with no publication stops the command with exit code 3 before anything is written. Under `--apply` the bundles are read with no lock held; then, for only the rows about to change, the refresh takes the publisher's advisory identity lock (`lock_publication_identity`, the lock the publisher classifies and writes under) and locks and re-reads the rows `FOR UPDATE`, so a licence a publish filled meanwhile is judged rather than overwritten and a publish on any other row never waits on the refresh.

The actions are `update` (the row is `UNKNOWN` and the README states a licence), `unchanged`, `not_found` (both `UNKNOWN`), `kept` (the README states none and the row keeps its known licence: `UNKNOWN` never overwrites a known value), `relicense_refused` (the README states a different known licence; reported, never written), `unreadable`, `ambiguous` (two registered bundles for one name disagree) and `unregistered` (no active definition names the publication). Only the README and LICENSE files are read, together bounded by `max_license_evidence_bytes` as at admission (a bundle over it is `unreadable`), so a bundle whose `dataset.toml` has drifted from the published revision refreshes like any other.

This is a deliberate exception to the rule above that licence evidence is read only when a receipt pins it. The refresh reads the catalog checkout's files as they are: a README edited since admission, or one the receipt never pinned (curation records `UNKNOWN` for those and will again on the next publish). A definition the pipeline would refuse to start (blocked readiness, or an admission decision that is not `pass`) is read like any other, because that state says nothing about the README the refresh reads and a drifted bundle is the common cause. The operator who runs the command is the attestation, which is why it is admin-only (the stored `users` role decides, so an operator demoted below `is_admin` is refused), dry-run by default, and prints the digest of every file read. The digest is not stored on the row: `license_source` is written exactly as curation writes it, so a later pipeline run of the same version meets its own licence and classifies as a duplicate instead of `identity_conflict`. A run whose receipt still pins no README curates `UNKNOWN` again; that manifest is the stored one byte for byte, so publish answers duplicate on the digest and the refreshed licence stays.

### Task-tree verification: declared metadata over a full re-hash (254-D)

Full-mode validation's per-task check historically re-derived `task_tree_digest` from scratch: open and `sha256` every regular file under every task directory (`_directory_resources`), then compare the result to the receipt's declared aggregate -- the only way to check a value when the receipt kept no other record of how it was computed. That re-hash was the platform's dominant HDD read pattern during a large dataset's publish.

When a task's `conversion_index` row declares `task_tree_manifest_digest`, `_task_tree_resources` instead: (1) reads the task's own line from the sidecar `_work/task-tree-manifests.jsonl` (each row is `{source_task_id, harbor_name, files}`, joined by `harbor_name` rather than `source_task_id` -- a many-to-one bundle such as agentworldbench repeats one `source_task_id` across several harbor tasks) and checks the line's own digest, computed over its canonical JSON plus a trailing newline, against the declared value; (2) reconstructs `task_tree_digest` from the sidecar row's declared per-file `{path, digest}` pairs entirely in memory, catching a self-inconsistent manifest with zero disk reads; (3) `lstat`s every declared path and requires an exact match on `size`, `mtime_ns`, and `ctime_ns` against the real tree, plus an exact file-set match (no missing or undeclared file) -- metadata only for settled files, with a racy-clean guard against same-tick rewrites; (4) reads and hashes a small, deterministic sample of files (`ImportLimits.tree_content_spot_check_files`, default 8) as the one bounded real read. A task with no declared manifest digest -- any receipt built before `HP_RECEIPT_TREE_MANIFEST_REF=1` was set -- falls back to the original full re-hash unconditionally, so no previously published bundle loses any trust; adoption is per-bundle, flipped on once this stage is deployed. The sidecar is never held in memory: `_index_task_tree_manifests` streams it once in 1 MiB chunks recording only each row's byte offset and length by `harbor_name` plus the sidecar's write timestamp `min(st_mtime_ns, st_ctime_ns)` (a row over `ImportLimits.max_task_tree_manifest_line_bytes`, default 64 MiB, is a finding and is skipped; a repeated `harbor_name` is a finding for that task), and a task's line is re-read by `pread` from the unchanged file when that task is verified. A row that repeats a file path is refused. A file whose size changed is refused outright; one whose `mtime_ns`/`ctime_ns` moved (a copied, cloned or restored checkout), or whose `max(st_mtime_ns, st_ctime_ns) + tick_ns` reaches either the sidecar's timestamp or `validation_start_ns` (a racy-clean file whose matching stat fields could mask a same-tick rewrite, with `tick_ns` and `validation_start_ns` from `ge_api.services.fs_clock` using Linux `CLOCK_REALTIME_COARSE` and `CLOCK_REALTIME` fallback), is hashed individually in 1 MiB chunks and accepted only when its digest matches. Spot-checked files are hashed the same streaming way, never buffered whole. `tree_content_spot_check_files` is bounded to 0..1024 at construction. Residual window, by design: every check is a stat or a bounded read at a point in time, and the final walk re-verifies each file's stat identity against its own check and re-hashes any file that is still racy-clean against the sidecar timestamp or `validation_start_ns` (`_is_racy_clean`); a write that lands after that final check and before the report is returned is outside what any validator without filesystem snapshots can see. The conversion side never writes a bundle while it is being published: on the operator box the datasets repo's `bin/hdd-slot` (a flock the conversion pipeline takes for generation and receipt regeneration; it lives beside the bundles, not in this repository) serialises those writes ahead of a publish, and mid-publish edits are outside this system's threat model, as recorded for the curate cache and the persisted admission report.

This trades a guarantee (every byte hashed on settled trees) for a bound (a constant-size sample plus full hashing of timestamp-drifted and racy-clean files) and documented gaps: on a monotonic filesystem clock, same-tick unprivileged rewrites at or after the sidecar write (and during validation) are hashed rather than skipped; a same-tick rewrite landing right after `bin/build-admission-receipt` hashed a file but before the sidecar was written later remains a residual (outside this repo, because the manifest schema has no per-entry capture timestamp), alongside forged `mtime`+`ctime` pairs (root or offline image editing) and backward wall-clock/NTP steps.

## Stage 3: App-Facing Catalog (`bin/harbor-catalog`)

`harbor-catalog build` scans every non-hidden, non-underscore directory under `harbor-datasets/`, reads each bundle's `portfolio.toml`, every `dataset.toml` beneath it, every `tasks/*/task.toml`, `verification.json`, and (when present) `admission.json`, then writes:

- `harbor-datasets/catalog.json` (schema `1.1`): one entry per logical dataset with `id`, `path`, `family`, `apps`, `images`, `manifest_path`, `tasks_path`, `task_index`, `task_count`, `source.{id,revision}`, `readiness`, and, when the receipt exists, `admission.{path,digest}`.
- `<bundle>/task-index.json`: the per-task rows (`id`, `name`, `path`, `instruction`, `source_task_id`, `environment_subtype`, `has_*` flags, per-task `nop`/`oracle`/`real_agent` states) that Stage 2 consumes.

Readiness is computed per dataset from `verification.json` plus any structural problems found during the scan:

| Readiness | Rule |
|---|---|
| `blocked` | Any structural problem (missing `README.md`, `generate.sh`, `portfolio.toml` keys, `dataset.toml`, `instruction.md`, `environment/`, `solution/`, `tests/`, task-count drift against `expected_task_counts`, duplicate task names) **or** `verification.status == "blocked"` |
| `benchmark-faithful` | `verification.parity == "passed"` |
| `runnable` | Bundle-level `nop` and `oracle` outcomes pass (`passed`, `passed_*`, `functional_pass`; oracle may also be `not_applicable_no_gold_shipped`) |
| `generated` | Everything else: converted but not yet gated |

`check` performs the same scan without writing anything and exits `1` when problems exist. A bare `build` rewrites **every** bundle's `task-index.json` and the whole `catalog.json`. When other lanes are working in the tree, scope it: `harbor-catalog build --dataset SLUG [--dataset SLUG2]` rewrites only the named bundles' task indexes, and adding `--update-catalog` replaces only those entries in `catalog.json` while preserving every other entry. A typo'd slug fails loudly with exit `2`.

## Stage 4: Catalog Sync into the Platform

The API (`services/api`) reads the catalog from `ApiSettings.dataset_catalog_root`, default `~/HDD14TB/datasets/harbor-datasets`, and `dataset_envelope_root`, default `~/HDD14TB/envelopes`. Both defaults name this build box.

`POST /dataset-pipelines/sync` (admin) or `ge-ingest dataset-pipeline-sync [--catalog PATH]` calls `load_catalog_snapshot`. The route does not read the catalog itself: it runs `CatalogSyncWorkflow` on the dataset queue and waits up to 90 s, so the catalog is read and the definitions written on the orchestrator's host (beast) while the API runs elsewhere. A refusal comes back as the same 409 `{code, detail}`; no dataset worker answers 503 `workflow_dispatch_failed`. The CLI still reads a local checkout.

1. Parse `catalog.json` as a closed model (schema `1.0` or `1.1`; unknown keys and unknown readiness values are refused with `catalog_invalid`, duplicate logical keys with `catalog_duplicate`, an unreadable file with `catalog_unreadable`).
2. Build one `DatasetPipelineDefinition` per entry (`ge_core.dataset_pipeline`): catalog id, dataset/tasks/manifest/task-index paths, source identity, family, readiness, task count, the catalog adapter name/version, a `mapping_digest` over the entry, and the admission path/digest when present.
3. Derive blockers. `generated` and `blocked` readiness become `catalog_readiness:generated` / `catalog_readiness:blocked`; a missing receipt becomes `admission_receipt:missing`; otherwise calibration-aware sync re-validates the receipt and contributes its finding codes (`admission_receipt:digest_mismatch`, `source_inventory:*`, `conversion_index:coverage_mismatch`, `output_inventory:*`, `metadata:*`, `execution_evidence:*`, `license_evidence:*`). Any receipt that declares oracle calibration takes the full validation path regardless of its producer-authored readiness; ordinary receipts retain the cheaper sync validation. Only a passing full report whose exact receipt, catalog dataset ID, output manifest digest, source/task mapping, and control rows match a server-owned approval can promote `generated` to effective `runnable` readiness. A producer-authored `verification.json` value such as `oracle: "calibrated"` is neither read nor trusted by this promotion.
4. `replace_catalog_snapshot` replaces the registry rows and reports `active` (every entry) and `blocked` (entries with at least one blocker) counts plus the catalog digest.

A definition with blockers stays registered but cannot start a run: `start_run` raises `PipelineBlocked` (HTTP 409 `pipeline_blocked` with the reason list). `force_add: true` on the run request bypasses only blockers whose codes start with `execution_evidence:`, and only when the receipt otherwise validates with the full task-tree set; every other blocker is hard. A calibrated oracle that does not exactly match a server-owned approval emits `oracle_calibration:approval_mismatch`, which is an authorization failure and cannot be forced. A definition's task count alone never blocks a run.

**One unfinished run per definition (T67).** The partial unique index `uq_dataset_pipeline_runs_unfinished_definition` on `definition_id WHERE finished_at IS NULL` lets a definition hold one unfinished run, and `start_run` inserts with `ON CONFLICT DO NOTHING`. When the insert meets that run and it is still `queued`, unstarted (`started_at` NULL) and asked for the same way (same requester, `force_add` and conversion identity), the start is sent again under that run's own id and the run is returned, so a retry resolves a queued run with no code. The worker checks spending rights against the stored requester, so another user's retry is refused rather than re-driven. An earlier start may have landed, so nothing on the re-drive writes the row: a refusal, an unanswered start or a start answered under another workflow id (that stray is cancelled) leaves the run queued and answers 503 `workflow_dispatch_failed` with its id, unless the worker has set `started_at`. A re-drive that finds the execution closed with the row still unfinished answers the 409 below; such a run holds its definition until a user cancels it, which finishes the row (see the cancel bullet below). Any other unfinished run (started, `cancel_requested`, or asked for differently) refuses the start with HTTP 409 `pipeline_run_active` and its id in `detail.run_id`; the CLI prints `dataset pipeline run active: run_id=<id>` and exits 6, and the Dataset imports page shows `pipeline run active: run <id>` (a 503 names its run the same way). A run that finishes between the conflict and the read is still named, and the next start inserts. Migration `9c13d708c5b3` first sets `finished_at = created_at` on runs whose status is terminal and whose `finished_at` is NULL (the table has no last-write time), changing nothing else, and prints the count; then it refuses, listing each definition and its run ids, if any definition still holds more than one unfinished run. It builds the index in that same transaction, without `CONCURRENTLY`, so no duplicate can land between the check and the index; the build holds a `SHARE` lock (writes wait, reads run), and on 2026-11-28 the table held 736 rows in a 512 kB heap. Those rows came from the start path before #2923, which failed a dispatch without setting `finished_at`; every terminal write now sets it. Lanes affected: API, CLI, and the Dataset imports settings page.

Every start of `dataset-publish-<run id>` passes `id_reuse_policy=REJECT_DUPLICATE` and `id_conflict_policy=USE_EXISTING`, so a run id gets one execution: a second start attaches to the running one, and a start after it closed starts nothing and raises `PipelineWorkflowClosed`. That holds within the Temporal namespace's retention; after a closed execution is deleted, a start under its id runs again. The API route `POST /dataset-pipelines/{id}/runs` and the CLI run start both go through `start_run`:

- A start whose reply is lost is sent once more, the same start; the SDK may retry each call internally, and this code does not loop. A first start that finds the execution closed (a cancel's own start made and closed it) is accepted at once, with no second start. The second start attaching, starting or finding the execution closed is an accepted start: `start_run` writes nothing, logs one warning with the run id and the first error, and returns the queued run, with no 503. The API never writes a terminal state for a run Temporal may still take, so a late start can no longer meet a run the API already failed. Lanes affected: API and CLI.
- A first start Temporal refuses (`INVALID_ARGUMENT`, `NOT_FOUND` for the namespace, `PERMISSION_DENIED`: `PipelineWorkflowRefused`) has no execution and none can land: the run becomes `failed` with `workflow_dispatch_failed` and `finished_at` set, under the unstarted-only guard. The API answers 503 `workflow_dispatch_failed` with the run id in `detail.run_id`; the CLI prints `run_id=<id>` with the cause on stderr and exits 5.
- When the second start fails too, refused included (a refusal says nothing of a first start whose reply was lost), the run stays `queued` with no `error_code` and the caller gets the 503 or exit 5. That is the row an API crash after commit leaves; a cancel clears it (below), and a retry re-drives it (One unfinished run per definition, above). A run whose `started_at` is already set (the worker started it) is returned as accepted, with no 503 and no write.
- Cancelling a run whose Temporal cancel answers `NOT_FOUND` (`PipelineWorkflowMissing`) starts or attaches to the run's one execution and cancels it. That execution's first activity, `dataset_stop_before_prepare`, reads the row; `cancel_requested`, which the cancel wrote before any dispatch, or a row already finished, makes it run `dataset_mark_cancelled` (a no-op on a finished row) and end before any stage, so no admission validation, classification or publish happens. Temporal shows that execution cancelled when the API's cancel reached it first, otherwise failed with a `CancelledError` cause. A cancel that lands during that check takes the usual cancel path, which also runs no stage. `dataset_mark_cancelled` clears `error_code` and `error_detail`, since the cancel reached the run. A refused start finishes the never-started run as `cancelled` from the API; when the worker has already started the run, an execution holds it, so the cancel is still sent to that execution. A start that finds the run's execution closed, which ended without finishing the row, makes one describe (`closed_status`) and finishes the run from the API as Temporal closed it, since no writer remains: the same rule as after an accepted cancel, below. A describe that fails or finds no close is a failed cancel (the run stays `cancel_requested` with `cancellation_dispatch_failed`, and the route answers its retryable 503). Only a missing execution reads the definition. Temporal accepts a cancel of a closed execution without error, so after every accepted cancel `request_cancel` makes one describe (`closed_status`). While the execution runs, nothing more is written and its worker finishes the row. Once it has closed (terminated by an operator, or its finaliser out of retries) the API finishes the row as Temporal closed it, under `run_write_rule`, so a row finished meanwhile keeps its result: `canceled` writes `cancelled` (stage `complete`, codes cleared, as `dataset_mark_cancelled` does), and any other close writes `failed` with `error_code` `workflow_<close status>` (`workflow_failed`, `workflow_terminated`, `workflow_timed_out`, `workflow_completed`). A describe that fails is handled as a failed cancel, with no retry and no start. A terminated execution's publish activity can still be running after the API finishes the row. In both canonical publish and license-only updates, the publisher flushes its dataset/task or license changes and accepted receipt, then takes `FOR SHARE` on the run row as its final statement before commit. If the run has finished, the transaction rolls back with `publication_run_finished`. If the publisher takes the lock first, a cancel write waits only through commit and has no lock timeout. Lanes affected: API and the Dataset imports settings page (the CLI has no cancel). A start that fails any other way still sends the cancel, since it may have landed with its reply lost, and the cancel reaches that execution even on a worker without the row check. Any other failure, of the first cancel or the cancel after the start, leaves the run `cancel_requested` with `cancellation_dispatch_failed`, unless the run finished meanwhile, which keeps its result.
- No run is marked as an unknown start, and no reconciler sweeps queued runs: a cancel or a retry clears a queued run with no code.
- During a release, beast's dataset worker moves after the control plane and waits for open dataset runs (`infra/beast/release.sh`). Until it moves, an execution a cancel starts runs on the old worker, which has no `dataset_stop_before_prepare`: `prepare` may begin before the API's cancel lands, and if that cancel fails the run goes on like any run whose cancel failed, with the 503 asking for a retry.

After deploying a new calibration approval, refresh the selected bundle's
catalog receipt digest and synchronize it. For DRA this is intentionally scoped
to one bundle:

```bash
bin/harbor-catalog --root /mnt/HDD14TB/datasets/harbor-datasets \
  --dataset dra-bench --update-catalog build
ge-ingest dataset-pipeline-sync --catalog /mnt/HDD14TB/datasets/harbor-datasets
```

The first command deterministically preserves every unselected catalog entry;
the second performs the full server-owned calibration validation before the
stored definition becomes runnable.

## Stage 5: Temporal `DatasetPublishWorkflow`

For a slow or failed run, start with the [operator checklist](../runbooks/main-vm.md#follow-a-dataset-publication).
The workflow uses three identities. Keep them separate when investigating retries.

| Identifier | What it tracks | What changes on recovery |
| --- | --- | --- |
| `definition_id` | One catalog definition with at most one unfinished run | A change to the definition can invalidate a pending retry. |
| `run_id` | One workflow attempt, including its activity retries | A scheduled or manual resume creates one successor with `resume_of` pointing to its parent. |
| `publication_dataset_id` | The version to select on the platform | Replay must return the same ID. It becomes available at commit, before workflow completion. |

The manifest digest identifies the content within a storage namespace.
The worker can recover a lost receipt by checking the live object generation.
It can reuse a proof for the same generation and size. A new generation needs
a fresh content check. A small change can therefore take substantial time to
validate even when very little needs uploading.

`POST /dataset-pipelines/{definition_id}/runs` (or `ge-ingest dataset-pipeline-start <definition_id>`) inserts a `dataset_pipeline_runs` row (`status = queued`, `stage = queued`, `workflow_id = dataset-publish-<run_id>`), or takes the definition's unstarted identical run (One unfinished run per definition), and starts the workflow with the definition **pinned** in the request. Activities live in `dataset_activities.py`; the workflow body is deterministic and runs each activity with a 24-hour timeout and a five-attempt exponential retry policy. Every activity re-reads the definition and refuses with `catalog_definition_drift` if the registered row is no longer active or no longer equals the pinned copy.

| Stage | Activity | What it does | Distinct failure codes |
|---|---|---|---|
| (before `prepare`) | `dataset_stop_before_prepare` | Reads the run row (30 s start-to-close, the finaliser timeout); when it holds `cancel_requested` or is finished, the workflow runs `dataset_mark_cancelled` and ends with no stage run (behind `workflow.patched("dataset-stop-before-prepare")`, so executions begun before it replay unchanged) | — |
| `prepare` | `dataset_prepare` | The run's one full admission validation (254-F): its `AdmissionReport` is persisted on the `dataset_pipeline_runs` row (`admission_report`, the canonical JSON text; `admission_report_digest`, its receipt digest) rather than discarded. Also counts tasks in `dataset.toml`, resolves source publication metadata, and marks the run `running` | `catalog_task_count_drift` (manifest task count differs from the catalog), `catalog_path_forbidden` (dataset or envelope path escapes its root), `catalog_path_incoherent`, `pipeline_registration_missing`, admission finding codes |
| `convert` | `dataset_convert` | No-op stage marker; the bundle is already Harbor-shaped | — |
| `curate` | `dataset_curate` | Loads `prepare`'s persisted report (254-F) rather than re-running full-mode validation, after checking its digest still matches the pinned definition's `admission_digest`; falls back to a real validation if nothing usable was persisted (a persisted pass report is usable only when it still carries the product metadata a live validation would have insisted on, non-empty title and summary included; one without it is revalidated, never reused). Atomically curates the bundle into the envelope (`harbor-dataset-manifest.v1.json` plus `admission-report.v1.json`) and records manifest digest, task/failure totals, and dedup metrics. An existing envelope is re-verified against the receipt rather than rebuilt | `admission_receipt:digest_mismatch`, `incomplete_envelope_requires_operator`, curation refusal codes |
| (workflow) | — | Refuses when `failure_total != 0` or any of inventory, converted, and curated task totals disagree | `curation_incomplete` |
| `publish` | `dataset_publish` | Also loads `prepare`'s persisted report (254-F), same fallback rule as `curate`. `HarborDatasetImporter` (its manifest byte bound is the 32 MiB default or 32 KiB per admitted task, whichever is larger) + `PostgresDatasetPublisher`: uploads manifest and task trees to object storage (CAS) and commits the dataset/task rows in one transaction; task rows land `benchmark_reference` and `accepted` with no per-task review (principal decision, 2026-09-28). An UNKNOWN-to-known license backfill on an otherwise-identical manifest updates the publication's license fields in place instead of raising `identity_conflict` (ticket 134). Requires the requesting user to be an admin or a dev (`Principal.is_admin`, checked in `dataset_activities.py`). A refused or unsupported report fails the run as `publication_<status>` with `error_detail` listing each diagnostic as `code: detail`. A storage or network `OSError` raised inside the publisher is not a refusal: the importer re-raises it, so the activity fails retryably and Temporal runs it again; only a full disk and the import's job budget still refuse as `resource_limit` | `publisher_not_admin`, `pipeline_manifest_missing`, `publication_<status>`, `publication_missing`, `identity_conflict`, `license_metadata_updated` (diagnostic, not a failure) |
| `verify` | `dataset_verify` | Finds the publication by the run's curated manifest digest, or, after a licence-only update that left the row's first digest in place, by the dataset id the publish stage recorded on the run. Confirms the canonical membership count and the legacy `datasets.task_count` both equal the curated total | `publication_missing`, `publication_count_mismatch` |
| `replay` | `dataset_replay` | Re-runs publish and requires `duplicate` with the same dataset id, proving idempotency | `publication_replay_mismatch` |
| `cleanup` | `dataset_cleanup` | Marks `stage = complete`, `status = succeeded`; envelopes are retained as evidence | — |

`curate` records the manifest's `provenance.upstream`, stored on the publication as `source_upstream`, from the first word of the catalog's `source.id`; words after it are notes, and `prepare`'s publication-date lookup dispatches by that same first word while recording `source_published_at_source` and `source_published_at_kind` alongside `source_published_at` on `dataset_pipeline_runs` and `canonical_dataset_publications`. `github:owner/repo` links to that repository and resolves `upstream_repo_created` on a matching commit SHA; `adapter:<name>` links to `adapters/<name>` in the Harbor repository at `main`, never queries Hugging Face as a raw `adapter:*` dataset slug, and resolves a date only when `source.id` or `source.revision` names an explicit non-Harbor GitHub or Hugging Face upstream paired with a verified 40-hex SHA; every other id links to `huggingface.co/datasets/<id>` and resolves `upstream_release` from a pinned `CHANGELOG.md` or `upstream_repo_created` from repo creation. When an admission receipt supplies `source_publication_date`, `curate` records `manual_verified` (`source_published_at_source` null). A publication already stored keeps its link. The next release of that name records the link built this way, and where the two differ it takes no predecessor, since selection matches on upstream.

For a task with a `team/` folder, the curator stages the root `task.toml` last.
It binds declared plugin files to the stored version before computing the layer
receipt and Harbor digest. It skips the source digest cache for that declaration
because a plugin edit can change the stored bytes while the source file stays
unchanged. Curation restores entry order after processing that declaration.
Removing the last plugin removes a previous stamp, even when the directory
has disappeared. Curation and import use 0644 for plugin fingerprints
so a legacy tarball and a layered bundle agree even for executables.
Neither path edits the checkout.

The workflow and standalone `ge-ingest dataset-curate` share a digest cache beside the envelope root. A reusable row records a ctime observed on the source file's device before hashing. Both the file's mtime and ctime must strictly precede that reference. The curator observes the staging directory when it is on the same device, and it also observes source metadata as it walks a separate or read-only device. A qualifying stat match can reuse a verified pool blob without reading the source file. Equal or newer timestamps and cache rows without a recording reference use the existing staging and hashing path. Previously written cache rows require a full staging pass on the first curation after upgrade.

**Upload concurrency ([ADR-0076](../adrs/adr-0076-independent-dataset-transfers.md)).**
Registered GCS imports validate one task or component tree at a time.
After preflight, at most `storage.upload_concurrency` workers stage one
file each. Each distinct digest gets a single slot, whether it is a loose
file, layer, component or shared blob. The header also uses a slot.
The worker counts successful receipts, including the header. It skips
verified transfers on recovery and still validates app-bearing trees in full.

Claims expire after ten minutes. Contested keys defer independently. On
a transient failure, workers finish the pass before retrying affected keys
with jitter. After four passes, look for `dataset_upload_deferred` and the
per-object `error_class` and `retry_at`. [ADR-0078](../adrs/adr-0078-dataset-recovery.md)
describes the separate retry timer. Inspect counts and due time with
`ge-ingest dataset-pipeline-status RUN_ID`. Use
`ge-ingest dataset-pipeline-resume RUN_ID --as-user REQUESTER_ID` or POST
`/dataset-pipelines/runs/{run_id}/resume` as the original operator with administrator and owner access to
resume early. Cancel the scheduled retry from Dataset imports. A new
attempt retains the first envelope and skips completed preparation. A bad receipt refuses publication. Standalone
imports and replay keep the existing tree upload and cancellation behavior.

**Publication commit fence ([ADR-0077](../adrs/adr-0077-dataset-publication-commit.md)).**
After a registered streaming upload the worker compares declarations,
fresh receipts and live generations for the entire manifest including its
header. A duplicate or license-only import repairs missing keys before linking.
Missing keys after transfer defer publication. A changed generation during a read
retries. A stable digest or size mismatch refuses the publication.

The publisher checks the run early without a lock. New publications and
license updates lock identities again and repeat classification. An exact
duplicate goes directly from verification to its receipt transaction.
After the writes flush, the last commit hook links the dataset ID to the run. It requires the same manifest and requester, an unfinished run
without a cancellation request and an empty or identical link. If cancellation
wins, the transaction rolls back. If publication wins, cancellation preserves
the link. A duplicate or license-only update links its receipt in the same
way. The standalone CLI skips the run check. A retry after commit rechecks
admission, taxonomy and administrator access before reading the committed
link and successful receipt. The workflow still verifies and replays the import.

**A stalled stage (T27).** `prepare`, `curate`, `classify`, `publish` and `replay` heartbeat through `ge_api.activity_heartbeat` and carry a 10-minute heartbeat timeout (`PULSED_ACTIVITIES` in `dataset_workflow.py`). A stage whose worker died is retried after that, not at the 24 h start-to-close, which still bounds each attempt. A stage cut off by a worker shutdown (30 s grace) is reported as a retryable `WorkerShutdown` failure: it runs again on the next worker, and the run is never marked cancelled. Because a timed-out attempt's thread can still be running, curate stages each attempt in its own `.<run>.curating.<attempt>` (and `.revalidating.<attempt>`) directory, and one atomic rename picks the envelope. An attempt that finds the envelope already landed, before curating or by losing the rename, validates that envelope by digest in the same attempt, so a landing during the last attempt still completes. Once the envelope has landed, curate removes the staging that earlier attempts left, including unnumbered staging from a worker that predates per-attempt directories. A final directory without a manifest is refused as `incomplete_envelope_requires_operator` before anything is curated. Every run write goes through one state machine, `run_write_rule` beside the run table, applied by the dataset worker's writes and by the API's dispatch-failure and cancel writes. A failed dispatch sets `finished_at` only when Temporal refused the start, because otherwise Temporal may have accepted it and its worker may still take the run on to its own result. A stage write may repeat the run's stage or move it forward in the order of `DATASET_PIPELINE_STAGES`, the list the table's `stage_closed` constraint is built from, and never back; a late attempt of a stage the run has passed fails with `pipeline_run_stage_passed`. A finished run (`finished_at` set) takes no further stage or status write, which fails with `pipeline_run_finished`. The first terminal write (`cleanup`, `mark_failed` or `mark_cancelled`) wins, and a later one is a successful no-op, so a retried cleanup or a cancel finalized after cleanup leaves the run succeeded. A write of facts alone, such as the publication link, always lands, so a run cancelled while publish commits keeps the link to its publication. A cancel request writes `cancel_requested` under the same rule in one UPDATE, so a run that finished between the request's read and its write refuses the cancel as already finished and keeps its result.

**Recording the publication predecessor (#2910).** With reuse disabled, the registered worker records the decision after full import validation. With reuse enabled, it records the decision after authenticating the current manifest and before validating its objects. The worker compares plain numeric MAJOR.MINOR.PATCH versions and selects the highest compatible lower release of the same canonical name and upstream recorded before the run was created. A tie, unsupported target version, or app-bearing target or predecessor records full. Before opening the stream, the worker checks the size reported by CAS against the existing manifest admission allowance for the predecessor's recorded task count. It verifies the exact reported bytes, digest and canonical V1 schema, and checks for trailing data. An unreadable or unverifiable candidate records full. The current task-size admission limit applies to the target. The worker records its dataset ID and SHA-256, or records an explicit full decision. One conditional write accepts this decision only while the target manifest still matches and the run is unfinished, undecided, and has no publication receipt. A competing attempt uses the winner's decision. Replay reopens a pinned manifest by the same ID and digest and fails if it cannot verify it. Replay of an undecided legacy run uses the full path. The log line `dataset_publish_predecessor` records `run_id`, `decision` (recorded, retained or legacy), `selection` (pinned or full), and the two base identities. Both publish and replay use the stored decision and retain the authorization and target CAS checks.

**Reusing a verified predecessor (#2910).** The registered worker reads the hidden setting `GE_API_DATASET_REUSE_PREDECESSOR` (default false; `infra/beast/env.example`, the template for beast's worker env, sets it true). With reuse enabled and a verified pin, a new dataset version publishes from that predecessor: an object that both inventories list with the same digest, size and kind, and that the current manifest or a current layer references, is neither copied from the envelope nor uploaded again, and every other object is. Validation still covers every task. Semantic reads of carried files verify CAS content. The importer verifies new objects into private snapshots and uploads them once per digest. The publisher keeps the full V1 manifest and ordered membership, checks presence and size for the complete inventory, and verifies the SHA-256 of every carried object before a new publication, replay receipt or license-only update. On GCS, a matching live generation can use a proof from an earlier SHA-256-verified read. The first use of an unproven generation streams its bytes on the storage thread pool with at most `upload_concurrency` readers open at once (`GE_STORAGE__UPLOAD_CONCURRENCY`, 32 by default), and each finished read starts the next object. Each reader hashes and discards one range at a time. A failed reader cancels the remaining reads and no further object opens. If reads fail together, a `CorruptObject` is raised over a provider error, so the publication is refused instead of retried; a read still in flight when the others are cancelled reports nothing, and a retry reads it again. All readers close before the attempt exits. When every carried digest verifies, the publisher records the proofs only if live generations match at the recheck. When the pass ends in an error, it first records a proof for each object already read and verified in full, then raises that error, so the next attempt reads only the rest. A finished conditional read proves that stored generation whatever happens afterward, and the recheck alone decides whether the publication is accepted. A cancelled attempt or a stopped process saves nothing from its pass. Each range read of a cold GCS pass makes one attempt, so a transient provider error ends the pass. The generation lookup is different: each metadata batch retries a transient provider error as the presence check does, and a cancel, however often repeated, waits for the batch in flight. Local CAS captures carried-file identities, verifies every carried digest, and rechecks the identities before a successful gate. A recorded pin that is missing or no longer verifies, a missing or wrong-sized object, or invalid current content refuses the operation. Predecessor reuse does not apply when the run has no pin (no compatible lower release, a tie, an unsupported target version, an unreadable candidate, or the replay of an undecided legacy run), when the target or the predecessor manifest carries apps, and for standalone imports and dry runs. Sparse entry also refuses an app-bearing target with `sparse_apps_unsupported` if offered a pin. Beast's worker state and the log lines that show which path a run took are in the [main VM runbook](../runbooks/main-vm.md). Turning predecessor reuse off retains stored run decisions. Exact-manifest recovery remains independent of this switch.

**Recovering an interrupted upload ([ADR-0075](../adrs/adr-0075-dataset-upload-inventory.md)).**
After preflight, a registered GCS publisher binds the run in `dataset_upload_runs`
and declares the manifest in `dataset_upload_objects`. The worker checkpoints
distinct object receipts in batches of 500 and flushes the remainder at exit.
Another attempt at the same manifest in the same bucket checks every live
generation, including PUTs whose responses never arrived. Only verified
objects skip local snapshots. The run retains its predecessor decision for replay.
A recovery plan uses only the live inventory to choose reusable objects.
A deleted object comes from the retained
envelope even if the predecessor listed it. Recovery still validates the
current task layers and taxonomy. App-bearing manifests keep full tree
validation. Replay, dry runs and standalone imports skip inventory recovery.

**Cold GCS verification on frontiercs-2 (#2910).** The 1.0.1 inventory has 22,053 unique digests and 14.77 GB. A cold one-file delta at that size needs about 35,488 media ranges. A read-only Beast sample of 48 small and 12 one-MiB ranges estimates about 58 minutes of serial media time. An isolated 4,096-object, 256 MiB fixture with 20 ms simulated range latency took 93.93 seconds serial and 7.73 seconds with 16 readers. Applying that observed ratio to the Beast sample estimates 4 minutes 47 seconds of media time at 16-way, plus metadata and database work. Both figures used 16 readers. The pass at its default width of 32 has not been timed. The estimate depends on available bandwidth and provider latency. Warm generation proofs skip the body reads at the integrity gate.

**Upload stall alerts ([ADR-0074](../adrs/adr-0074-dataset-upload-stalls.md)).**
During a pipeline run's `object_upload`, 60 seconds without another completed
file triggers one `dataset_upload` warning on Beast. The API receives
`ge_dataset_upload_alerts` on its shared PostgreSQL listener and emits a
CRITICAL line for the existing monitoring policy. Search by run UUID and
manifest digest. Compare `files` with the attempt total and `last_progress`
with the worker log. A new receipt rearms the deadline and logs `recovered`.
An interrupted stall ends with `stopped`. The alert ends with the upload
attempt, including on cancellation, so the time between attempts is quiet.
If the API listener was disconnected, use the worker log for that interval.

**Reading a slow publish (#2909, #2910).** The run row's `stage` does not move inside a long activity, so the dataset worker's log carries the counts. On beast, read them with `journalctl --user -u ge-dataset-orchestrator --grep publish_progress`. Each line is `publish_progress run=<run id> dataset=<name> stage=<pass> state=<started|running|done|stopped> files=<done>/<total> elapsed_s=<seconds to three decimal places>` (`ge_core/publish_progress.py`). Filter by `run=`, because nothing stops two runs of one dataset being active at once. A `running` line follows the first file or task that finishes 30 seconds or more after the previous line, so a pass that finishes neither logs no `running` line. On success, the publish activity stores the completed upload duration in `dataset_pipeline_runs.upload_seconds` alongside the publication ID. A duplicate or replay preserves that value.

The passes are `dataset_curate`, then inside `publish` `import_object_check` (declared objects read and hashed from the envelope), `import_snapshot` (task and component trees copied), `import_object_copy` (objects outside any tree), `object_upload` and `declared_objects_check` (one full-set CAS query). `dataset_curate` logs `files=<done>` with no total, which is unknown until the walk ends, plus `tasks=<done>/<total>`. Its `dataset` is the catalog id; the other passes use `name@version`. `publish` logs `object_upload` when it reaches the upload stage and `declared_objects_check` when it checks the declared inventory. A duplicate and a license-only update upload nothing, in the worker and the CLI alike. A sparse duplicate or license-only update still logs `declared_objects_check`. Full replay logs the import passes. A retried `curate` that re-verifies an existing envelope logs `dataset_curate` again. `stopped` means the pass ended without finishing.

Work that finishes after its pass has ended is not counted. A `running` line decided just before the end can still be written after the `done` or `stopped` line, because the log call is outside the lock on the counts. An `Exception` raised while writing a progress line is dropped, so it cannot fail the publish or replace its error. If the `started` line is the one that raises, that pass logs nothing more.

Quiet alone does not prove a hang. This work moves no count:

- `prepare`'s admission validation.
- `publish`'s precheck before `object_upload`. It reads each task's files when a taxonomy report is set, then classifies under the publication locks.
- In `object_upload`, the parse, content hash and symlink check of each task tree. They run before that tree's first file is stored, so the first upload count waits until the first tree is hashed.
- In `import_snapshot`, the checks on a copied tree before the next tree is copied.
- The publication transaction after `declared_objects_check`.
- In curation, the work after the last task: closing and pruning the object store, writing the manifest, then the activity's checks of the envelope.

Two CLI commands log passes on stderr with no `run=`, since neither belongs to a pipeline run. `ge-ingest dataset-curate` logs `dataset_curate` with the source folder's name as `dataset` and no task total. `ge-ingest dataset` with `--expected-digest` logs the same import and upload passes as the worker's `publish`. Its dry run stops after `import_snapshot`.

Terminal handling: any activity failure calls `dataset_mark_failed` with the cause's error type (or `pipeline_activity_failed`), which sets `status = failed` on an unfinished run; cancellation calls `dataset_mark_cancelled` (`status = cancelled`), likewise only on an unfinished run. The closed vocabularies are `status ∈ {dispatching, queued, running, succeeded, failed, cancel_requested, cancelled}` and `stage ∈ {queued, prepare, convert, curate, classify, publish, verify, replay, cleanup, complete}` (`DATASET_PIPELINE_STAGES`). A `succeeded` run is what the platform surfaces as a loaded dataset.

The publish step is the Import Module of [conversion-import-boundary.md](conversion-import-boundary.md); the workflow shape follows [temporal-orchestration.md](temporal-orchestration.md).

## Stage 6: Trial Execution and Ingest (`ge_worker`)

Trial ingestion retains owner-only provenance from private skill execution metadata.
The marker survives source-job deletion and subsequent ingestion cannot clear it;
trial details, streams and artifact routes enforce it for admins as well as other users.
Stream resolution checks both frozen job privacy and retained trial privacy before
opening local, shipped or relay output. UUID and live-name references, including
the agent/grader alias, follow the same policy; ordinary admin access remains.
Benchmark recipients may stream ordinary shared jobs, including retry lineage.
Open streams recheck the grant and privacy boundary through an authorization
cache keyed by job, trial name and reference type. Recipient-wide grant invalidation clears those entries on
commit; draft streams keep their task/draft authorization scope.

Once published, tasks are runnable through the durable job service in `services/worker/src/ge_worker/service.py`:

```
submit -> queue -> run via JobRunner -> poll -> ingest -> ack
```

- **Startup** (`main.py`): asserts the database schema is current and that the verifier image can run the judge (`assert_verifier_parity`) before serving any task queue, then runs a Temporal worker whose `JobWorkflow` drives each job row.
- **Admit and launch**: the dispatcher's admission pass reserves a job matching the worker's `kinds` and served environments, and the job workflow's launch activity starts it; the runner handle (`external_ref`, `output_dir`) is persisted immediately after launch so a restart resumes polling instead of re-queueing.
- **Runners** (`ge_core.ports.runner.JobRunner`): `LocalHarborRunner` starts `harbor run` in its own session on docker; `GcpBatchRunner` submits to GCP Batch (`GcpBatchSettings`: project, region, staging/output bucket, boot image families baked per dataset). Harbor owns fan-out, concurrency, attempts, and pass@k; the worker owns durability and pre-flight cost metering.
- **Gateway provenance**: `JobSpec.gateway_credential_source` records whether a
  gateway job runs on the owner's keys (`CredentialSource.OWNER_KEYS`, stored as
  `platform`) or a user's own, without carrying provider secret material. Remote runners still receive only the private, job-scoped gateway
  runtime payload.
- **Ingest**: `ge_worker.ingest` re-exports `ge_api.services.results.ingest_job_result` / `ingest_trial_result`, which write trial and reward rows; the job is then acked terminal. Since 2026-11-14 (#1610), `ingest_job_result` also ends by writing a job's calls-only serving-provider rows from its direct-lane trials (platform-gateway, "Serving provider"). Since STA-101 it also stores a gateway judge's metered spend in `jobs.judge_cost_usd` when the worker's terminal ingest read any (`judge_usage`), a matching receipt's replay included, never below a stored one and never in the agent's `cost_usd` ([platform-gateway.md](platform-gateway.md)). Since STA-177 it records where the job's `cost_usd` came from in `jobs.cost_measurement_source` (Harbor's reported cost, the gateway's reading, or the trials' own source), which the retry ceiling reads ([run-submission.md](run-submission.md)); an imported CLI run copies its trial's. If a failed or cancelled job has no Harbor result, terminalization can still store metered agent and judge spend without creating trial or reward rows. Ingest also wakes, once per ingest, the dataset leaderboards that show a configuration that gained an observed effort level ([live-events.md](live-events.md)). A grading replacement's score also asks for a recheck of its source's failure once the ingest commits (#2534, [run-outcome-classification.md](run-outcome-classification.md), Backfill).

GCP estate for project `general-envs-poc-20260824` (buckets confirmed by listing on 2026-09-02): `-cas` (content-addressed `sha256` blobs), `-batch` (live `jobs/` scratch, and the trees of runs begun before U9 moved phase trees to `-cas` on 2026-10-02), `-evidence`, `-quarantine`, `-staging`, and `-tfstate`. Topology detail is in [two-vm-gcp-batch.md](two-vm-gcp-batch.md) and [content-addressed-storage.md](content-addressed-storage.md).

## Retained CLI Evidence Projection

### Explicit repair of evidence for an existing publication

`--existing-publication-evidence` requires both `--publication-id DATASET=UUID`
and an exact `--run-id DATASET=RUN_ID`. It parses the catalog's schema and
identity selectors without re-admitting the mutable Task source. It does not
change catalog readiness, create an admission receipt, or publish Task bytes.
The default inventory, unscoped imports, and `--follow-up` retain their source
admission and maintenance checks. The importer still resolves the canonical
publication UUID/name and each stored Task UUID/digest membership before any
CAS upload. Selected trials and paired analyzer trials must be completed,
nonerrored, and finitely graded; exact retained analyzer evidence must include
supported outcomes for both `reward_hacking` and `task_specification`.

A completed trial with an agent error whose reward Harbor's error policy table counts (an
exhausted budget such as `AgentTimeoutError`, or a refusal such as `AgentSafetyRefusalError`;
since issue 1863 never `NonZeroAgentExitCodeError`, which import status marks `failed`)
remains eligible when Harbor produced finite, successful grades, including aggregate errors superseded by the exact root or
namespaced step score. Shared dimension collection leaves out a team grader's declared
[seat scores](run-outcome-classification.md#seat-scores-and-seat-use), preserves duplicate and unnamed
step namespaces and refuses malformed, conflicting or nonfinite step rewards, and returns no
dimensions (voiding any prior step rewards and clearing stored `TrialReward` rows on ingest) when
`EgressPolicyFatalError` appears on the trial or any `step_results` entry. This applies to real-agent and paired analyzer imports,
including protected evidence. The importer retains the earned score and raw Harbor
record while clearing the effective error. A finished budget-exhausted attempt
whose verifier started and left no reward or grading error reads as a graded 0 at
ingest, in import status and replay (`_status`), and in analyzer selection. On Batch,
assigning 0 requires checked grader sidecars from bound evidence. The protected
`numeric-grading-v1` projection still refuses it: that derivative discloses only the
grader's own numbers, and this grader wrote none. Missing evidence, failed graders and
proven zero-model-call attempts still fail the existing completion checks. Since
2026-10-14 so does a multi-step run in which any step raised other than a cancellation or an
error whose reward Harbor counts beside the trial's successful grade, its `reward` with finite dimensions and no reward error a root error would fail on (an eligible rewardless budget-exhausted step counts as described above)
(`classify_step_failures`, including a step only the agent-phase record holds):
import status is `failed` and grade admission refuses it, as live ingest does ("failed attempt (step)" in run-outcome-classification.md).
A split Batch run whose grader result holds no agent error takes its agent record's: an error Harbor
does not count there makes import status `failed` (`cancelled` for a cancellation), as live ingest
fails it through `classify_agent_record` (issue 1863 review).
Since 2026-11-13 so does a grade whose grader said its own run did not score, such as an apex
`grade_details.json` whose run status is not `completed` (a check crashed)
(`classify_grader_refusal`), whether or not the agent raised: import status is `failed` and grade admission refuses it with
`verifier_not_scored`, as live ingest does ("A grader that says it did not score" in run-outcome-classification.md).
Since STA-170 P4 (2026-12-03) so does a run with no reward and no agent error whose artifact
copy failed, when no earlier check named a cause (`classify_collection_lost`, after
`classify_grader_refusal`): import status is `failed` and grade admission refuses it as
`artifact_collection_failed`, as live ingest does ("failed attempt (agent)" in run-outcome-classification.md).
Since STA-571 PR 2b (2026-12-09) so does a multi-agent team run whose `sandbox-ledger.jsonl`
records a failed pre-verifier checkout (`classify_team_checkout_failure`, right after
`classify_grader_refusal`): import status is `failed` and grade admission refuses it as
`verify_checkout_failed` rather than admitting a stale workdir's `0.0`, leaving cancelled trials unjudged.
`collect_team_checkout_failure` streams `sandbox-ledger.jsonl` line by line without a reader
byte cap, including when Batch ingest reads a stored tree. If the file cannot be read,
it returns `None` and the trial follows the ordinary path, which can leave a stale `0.0` scored.
Replaying that retained timeout evidence also repairs a formerly failed imported
job when its completed grade passes these checks, clearing its stored error and
failure fields. Cancelled imports keep their cancellation status, fields and
cancelled trial counters during both real-agent and analyzer replay.
Analyzer selection excludes failed-attempt timeouts before choosing the newest
candidate, retaining an older valid analyzer when the newest timeout made no calls
or its authority is refused. Protected publication repairs apply their strict
completed-grade evidence validator before selecting a timeout analyzer; ordinary
imports retain the existing isolation-unproven compatibility policy.

The explicit legacy `--evidence-policy numeric-grading-v1` option retains a
complete original and creates a deterministic numeric derivative for indexed
grading and analysis data. The derivative omits rich diagnostics and records
those omissions; an analysis trial's derivative also withholds the trajectory's
resolved model and reported CLI version. Authorized artifact routes recover the available original,
including analysis trajectories, explanations and reference-bearing reports;
if the original is missing or its store is unavailable, the derivative remains
readable. All imports default to `full`, including existing-publication repairs.
The explicit admin evidence inventory and final import both recognize retained
typed ATIF agent/model steps when subscription harness usage counters remain zero.
This does not promote filesystem evidence authority or rewrite recorded usage;
ordinary filesystem ingestion continues to require its existing trust boundary.
The same admin authorization applies to paired analyzers, including numeric
projections that keep typed call counts internally for classification only.
Only when retained typed calls rescue zero-counter legacy or host-attested evidence,
their count is
bound to the exact ATIF SHA, including successfully graded agent timeouts. Apply rechecks the source binding and verifies the
copied snapshot bytes before any CAS upload; drift is refused without inventing
usage or changing the original trajectory.
This same-trial binding does not substitute a Batch grader trajectory for the
separate source-agent phase tree used by the existing Batch import path. For
Batch-backed imports whose positive retained typed calls rescue zero usage,
preflight and the first upload boundary rerun the existing
Batch conjunction and compare the retained phase digests, receipt, source-agent
call count, and ATIF SHA. A rehashed replacement phase cannot replace the
original inventory proof. Planning groups only identical original phase roots and expected
attestation digests, checks every selected candidate, and avoids a redundant
pre-copy phase hash. Upload callbacks remain fresh for each capsule; no result
is cached across uploads. Typed-authorized full capsules also verify copied
result/lock bytes against the supplied original trial digest before CAS.
Unrelated full-snapshot callers retain their existing behavior.

Original source job, trial lock/result, and analysis report hashes remain in
`CliJobImport`. Host-owned `JobSubmission.harbor_job_config` projection metadata
pins policy, explicit real-agent/analysis role, private snapshot digest, and
public snapshot digest. Before uploading either snapshot, storage computes
actual core layered-manifest digests from the staged original and derivative
and checks any existing projection metadata. Changed rich diagnostics,
tampered digests, policy changes, or role changes fail closed before CAS writes.
Readers attach only the public snapshot, read from the store with the normal
content verification and credential scrubbing. A private
snapshot digest is provenance, not authorization to fetch arbitrary CAS data.

`ge-ingest cli-runs` projects accepted historical Harbor trials into the same
task-run model without re-executing them. The command is dry-run by default and
can select a retained validation run with `--run-id DATASET=RUN_ID`. When a
catalog dataset has multiple published versions, repeatable
`--publication-id DATASET=UUID` selectors pin each evidence set to one immutable
publication instead of choosing the newest version implicitly.

A run's source and analyzer job references resolve under `--jobs-root`, and one that
leaves it through a link is refused as `run_evidence_invalid`. The optional
`--jobs-twin-root DIR` admits one exception, for a host that keeps job folders on a
second filesystem and links them back: the resolved directory must equal the same
relative path under `DIR`. A link to any other path under `DIR`, a twin path that is
itself a link elsewhere, and a link among the analyzer files being read stay refused,
and the catalog root has no twin. `scripts/cli-run-followup.sh` does not pass the
option, so the follow-up import still refuses linked jobs.

Each selected trial must resolve by Harbor task name or its recorded source-task
identity, together with the executed task digest, to exactly one membership
inside that publication. A canonical Harbor-name match is checked for agreement
before source-task fallback or digest filtering. Every explicit run selector
must match the selected entry through its catalog ID or dataset-root alias, and
two aliases cannot select different runs for the same entry. One run selector
also cannot match multiple selected catalog entries through overlapping aliases.
A run
whose executed digest equals no published digest ran an earlier revision of its
task: it attaches to the one membership with the same Harbor task name in that
same publication, and `cli_job_imports` keeps the executed digest beside the
canonical one (they differ), so the revision gap stays visible; the report counts
these as `attached_by_name`. A task name the publication lacks is skipped per task
and listed under `skipped` (`task_not_published`) while the dataset's other runs
import; a run already imported against another publication of the dataset is skipped
the same way (`attached_to_other_publication`). The name fallback does not apply to `--existing-publication-evidence` repairs, which keep the exact-digest rule. A run already imported for a different catalog dataset, or whose retained source changed since an import in another publication, is a conflict, and a dataset where no run's task is published exits non-zero. Runs attached by name stay off the dataset leaderboard, which keeps matching the executed digest exactly, and a partly imported dataset is finished with an explicit `--dataset` run because follow-up discovery skips any dataset with an import. Any other failure while planning or applying one dataset (a missing storage object, a database error) is reported for that dataset as `import_error` with the exception type and message, the other datasets still import, and the report is always written; the command exits non-zero. A name that matches several memberships, or a recorded source-task id that
names a different task, still fails the whole dataset closed.
Each publication selector must identify exactly one catalog entry, including
when catalog IDs and dataset-root aliases overlap across accepted entries.
Blocked entries count toward selector uniqueness before eligibility filtering.
Both conditions fail closed before any run, analysis, or artifact snapshot is
written. Apply mode stores only exact projections and content-addressed evidence;
replaying the same import reports those rows as already present. An empty
selected inventory retains its pinned publication identity so the dry-run and
apply reports still count already-observed task runs for that publication. A
non-empty plan resolves its publication once before resolving any trials, and
observed counts join each task-run projection to its exact import-provenance
publication rather than counting every publication that shares the task.

Apply mode imports each dataset in three steps (`apply_cli_run_import`). A first
transaction only reads: it plans the writes and notes which snapshot each existing job
row names. The uploads, and the reads of those earlier snapshots' manifests, then run
with no database session open, so a long upload holds no transaction for the database's
idle timeout to end or for a new Zero replication slot to wait on. A last transaction
plans again against the same publication without re-reading the source files, takes the
agent and model identity locks, writes the rows and attaches the stored snapshots. A
failed upload is reported as `artifact_error` before any of the dataset's rows are
written; objects already uploaded stay in the content store, and the next run reuses
them. A run that became importable during the upload has no stored snapshot, so the
dataset is reported as `import_conflict` and must be imported again. Ingestion can
still fetch a provider's price list inside the last transaction, limited to 5 seconds
and once per provider in each import.

A batch lane's finished run is served from the store, with no local cache (ticket 445,
`services/api/src/ge_api/services/run_outputs.py`), and since SN-U11 nothing of it is
copied to the API or worker host. `job_output_reference` returns a local lane's own
`output_dir` only while that host holds the complete tree (its job `result.json`); a
remote lane always reads the grader phase's shipped tree (the agent's for a job that
never graded), because the worker no longer extracts one
(`test_a_remote_lane_never_reads_this_hosts_tree`, deleted in STA-107). The shipped
tree is addressed by `phase_output_digests` and opened through
`job_logs.phase_storage`, the opener retained job logs already used for GCP. The
job's directory sits at `jobs/<job_id>` inside that tree. Since SN-U7 the API
never rebuilds any of it on disk: `load_stored_tree` reads the tree's layer manifest
(refused above `MAX_LAYER_MANIFEST_BYTES`, 32 MiB) into a `StoredTree` of
entries by path, and each route streams one entry through the store's verifying
reader. `trial_slice` limits the tree to job-level files and the requested trial's
own, each under the cap its reader already enforces (`MAX_SOURCE_BYTES` for traces,
`MAX_OUTPUT_ARCHIVE_BYTES` under `artifacts/`), so a measured grader tree's 1.4 GB
output archive is listed but never fetched; `trial_scope` drops a sibling trial's
entries as the manifest is decoded, so one trial's read never holds them. A stored file
has no modification time, so the files listing sends `modified_at: null` for it
(`web/src/data/trial-stream.ts` accepts null). A stored file whose bytes fail their digest
reads as unavailable (`_CorruptStoredFile`, an `OSError` every reader already treats as
a miss), so the rest of the listing still answers; a store fault while reading one is
`LaneOutputUnavailable`, which the app answers 503. A tail preview is one ranged read of
the last `MAX_ARTIFACT_BYTES` (`ObjectStorage.read_range`, unverified like the sniffing
`head`), so no JSON read holds a whole file; a download streams the whole object through
the verifying reader, and the web reads a cut agent trace whole from it. A trajectory
JSON download streams its source; when saved redaction context includes a
composite-length credential, it first scans direct tool-parameter schema roots for an
unambiguous `$schema` dialect and then streams in a second pass. Without those spans,
it uses one streaming pass. No temporary file is used. Only Draft 3's URI spellings,
with or without a trailing #, preserve dependency property names. Missing, ambiguous
and other dialects keep strict scalar scrubbing.
`run_outputs.py` gained a sibling selector, `trial_subtree`
(457): the same job/trial prefix match with no size cap, for the worker to rebuild
one trial's *full* evidence into a local-lane regrade wrapper
(`prepare_grading_retry`, see run-submission.md) rather than a capped browsing
slice; it is not reached from any route here.
A batch handle this estate cannot open (another bucket or project after a
migration) raises `LaneOutputUnavailable` and the routes answer 503, never the 404
that means "no such trial". `run_outputs.job_output_reference` is the one seam all three readers share:
`resolve_trial_artifacts` (through `resolve_job_trial`, which `prepare_trial_analysis`
also uses) and `resolve_trial_stream` each call it and close the lane handle they
opened (`aclose`). Finding a trial's files (`locate_trial_artifacts`) loads the job
without its seven side tables (`raiseload("*")`, STA-1493), so a finder step that reads one
raises instead of costing every file read a query. When masking is requested,
`resolve_trial_artifacts` loads the job once with `SCRUBBER_JOB_OPTIONS`
(`raiseload("*")` plus `gateway_route` and `credentials` only), reuses any
caller-supplied authorized `trial` (run-folder routes), reads agent-phase rows once
for `phase=agent`, and passes `before_io=session.close` so the scrubber releases the
DB connection before vault reads (STA-1493; `load_job_log_redaction_refs` checks
revocation and fetches capture refs in one query, and a rare legacy capture miss or
replaced secret re-opens and re-closes the session). On a lane bucket only a
missing object is a miss; a corrupt object or an outage raises `LaneOutputUnavailable`.
A running batch job's live preview is bucket-first too (ticket 445):
`resolve_trial_stream` opens the named store the agent VM pushes to
(`live_relay_store_for`, `LiveRelayReader`) and returns a `RelayTrialStream`
instead of a trial directory; the stream route turns its batches into the same
SSE events and, when the database says the job is terminal, loads the final
trajectory from the trial's slice of the shipped tree
(`relay_final_trajectory`), scrubbed with `job_logs.credential_scrubber`. No exact
scrub, or a bucket outage, ends the stream as `failed`, never with the raw
document. On the two-VM lanes the agent VM pushes under the agent trial's name while
the ingested row is the grader's regrade trial, so ingest records the link
(`results.AGENT_TRIAL_NAME_KEY`, `_ge_agent_trial_name`, read from the grader
trial's `lock.json` by `agent_phase_trial_dir`): a trial id resolves to its pushed
name, a pushed name resolves to its trial id, and the final document is read from
the graded trial in the grader tree, or from the agent tree (`phases=("agent",)`)
for a trial that was never ingested. An ingested batch trial with nothing pushed
under a name it is known by (ingested before the link existed, or its live
objects are gone) streams no steps and ends with its document; it is never a 404
(found on the dev-stack walk, 2026-09-18, job `35adaf19`). A batch job that pushed
nothing and has no ingested trial falls through to the slice path above.
On a lane bucket only `FileNotFoundError` means "not there"; any other recovery
failure raises `LaneOutputUnavailable` (503) rather than reading as a missing
trial. That includes a corrupt object: a manifest whose bytes do not hash to the
requested digest raises `ValueError` from `read_layer_manifest`'s own check, because the
bounded prefix read cannot verify itself. A file over its read cap is still a
refusal, not an outage. The artifact routes (`resolve_trial_artifacts`) apply the
same rule as the transcript and stream paths, so a failing bucket is never a 200
with an empty listing. On shared-CAS snapshots (`located.owned=False`), a store read
fault also raises `LaneOutputUnavailable` (503) in `open_job_trial`, while `CorruptObject`,
`LayerManifestError` and `TooLarge` return `None` and a retained CLI original's outage falls
back to its projection (`_locate_job_trial`, `STA-1583`). The job read is the one
deliberate exception: `live_trial_refs` logs a listing failure and lists no live
trials for that read, since the page re-reads it on each change to the job. The docker lane reads
the worker's files while this host holds the folder. For an ended job of a local
lane with no stored trial, whose folder is gone from this host, `live_trial_refs` names the trials whose shipped
folder holds a `.ge-live/meta.json` (STA-1581): a run cancelled before a trial was stored
has no other record of the name, and its page opens the stream by it. The worker ships the folder
(ticket 457, `_ship_local_output`) and, once that upload is verified and the row
committed, removes it; on a host without it, the `job_provider_phases` row lets
`job_output_reference` fall through to `default_storage` exactly as a batch job's
grader tree does, through `lane_output_storage_for`'s `LOCAL_SHIP_LANES`
branch rather than the batch handle `phase_storage` parses. `resolve_trial_stream`
no longer calls `read_meta` against that fallen-through tree for a terminal
local-lane trial: a materialised copy is a real `shutil.copyfile`, never a
hardlink, but the layer manifest only ever records `0644` or `0755`
(`REGULAR_MODE`/`EXECUTABLE_MODE`), so the live writer's `0600`
self-ownership check (`_open_control_file`) never matches it and every read
silently failed. Instead, for a terminal job with the folder gone it replays the
steps the run had streamed out of the stored tree (`_stored_stream`, STA-1581), with or
without a trial row, and the stream closes with the state the database holds. When the
stored tree names no such stream, cannot be read or is gone, a trial that has a row
(looked up by job id and trial name when the reference is a stream ref, not only by
trial id) gets a synthesized terminal `LiveStreamMeta` from the database and no steps,
the same shape the batch-lane "nothing pushed under this name" branch already returned. An SSE connection already open
when the folder disappears mid-poll hits the same wall inside `unleased_events`;
`_shipped_closing_events` (`routers/trials.py`) re-resolves through
`resolve_trial_stream` and closes with the state the job's row holds
(`relay_stream_meta`), not the one the stored meta was left with, and no trajectory,
rather than ending the stream `failed`.

A CLI import records `output_dir` as `cas:<digest>` (SN-U9); an older row keeps the
importer host's absolute cache path, whose leaf decodes to the same digest. After
authorization any API host reads that snapshot from the store like a shipped batch tree: its manifest is preflighted for
size and decoded, and each file is streamed through the verifying reader. SN-U7
deleted the API's artifact cache and everything that managed it (byte and entry
reservations, the 256-slot restore lock registry, abandoned-download reclaim,
eviction, `trial_artifact_cache_max_*`); there is no local copy to evict.
During CLI projection, copied live metadata and its sealed authoritative
trajectory are rebound to the projected job UUID before upload, allowing
UUID-based stream playback after a cross-host restore. The trial stream route
that plays a live `.ge-live/` directory re-reads its meta on a reported file change and on
a committed `job:<id>` notice (414), with no timeout asked of the watcher: the worker seals the
files before it acknowledges the job's terminal state (`store.ack`), whose commit announces
`job:<id>`, so a file watcher that goes deaf cannot hold
a sealed stream open past its `complete` event. Beyond the job's ordinary
readers, `_may_read_job_stream` opens the stream of a job a campaign board links
to every signed-in user. Before evaluating the
one permitted legacy repair that adds reconstructed aggregate reward details,
the importer reads the old snapshot's file digests from its manifest
(`_recover_snapshot_files`), and then compares the new snapshot's immutable uploaded manifest
against that baseline. The upload also records which reward-details documents
passed the declared aggregate-only shape, so the repair decision rests on recorded
digests alone. The repair runs only when no file named by the
verifier details registry is present, not only when `reward-details.json` is absent
(480): a trial graded by a check-list format such as AutomationBench keeps its own
file as the one details document, since a synthetic `reward-details.json` would
outrank it by registry precedence. Re-importing a run stored before that rule is the
second declared repair (`_synthetic_sidecar_replaced`): the snapshot may drop exactly
one `verifier/reward-details.json` when a registry-named details file sits beside it
(already copied by the full-evidence import, or newly added), every
other file byte-identical, and the dropped sidecar's recorded digest must equal the
bytes `result.json` still reconstructs to, so a real grader sidecar can never be
removed this way. A snapshot past `trial_artifact_snapshot_max_bytes` or `_max_files`
keeps the unavailable-artifact response; with no local cache, every read depends on
the store being reachable. Retained tar listings bound compressed bytes, every
member before type filtering, cumulative decompressed header bytes, regular-file
expansion, and individual member size, so directory, symlink, and
extended-header floods cannot bypass the scan budget.

An accepted run may retain an explicit non-empty `selected_trials` set and a
disjoint `excluded_trials` set whose union exactly covers its lock-backed
source trial directories. Only selected trials are projected. Analyzer
evidence applies the same target selection, while preflight still requires
every lock-backed analyzer attempt to have a readable result, a valid target,
and a UUID unique across selected and excluded directories. Analyzer targets
must belong to the declared selected/excluded source set. Source UUIDs are also
checked across that full set before the shared result reader loads rewards and
trajectory sidecars only for selected directories. Malformed files inside a
proven excluded analyzer directory do not quarantine selected trials; unreadable
identity evidence cannot silently turn an attempt into an exclusion. A source
trial's raw UUID is recorded before recursive payload sanitization, so an
otherwise excessive excluded payload cannot hide a collision, while any selected
source-result symlink or analyzer result that the shared reader cannot sanitize
invalidates the run. Without explicit selection, an unreadable abandoned analyzer
attempt remains skippable when the aggregate has complete matching evidence. Source
coverage is checked before selected names construct reader paths, and analyzer
UUID uniqueness spans every job named by `analyze_jobs`, not only each job in
isolation. A symlinked analyzer-attempt directory is rejected before filtering
because its target identity cannot be proven to belong only to an excluded trial.
Analyzer targets are classified before UUID enforcement: every selected attempt
needs a valid UUID and directory-bound trial name, while a valid excluded UUID is
still recorded for collision detection and a malformed excluded UUID is ignored.
Without explicit selection, directory binding is enforced after an analyzer result
is shown to match the retained aggregate, so a parseable abandoned attempt with a
stale embedded name and a different report cannot invalidate complete evidence.
Shared result reads retain deterministic path ordering with or without an explicit
directory subset. Selected source trial directories must themselves be regular
directories with symlink-free retained evidence so inventory cannot accept paths
that artifact preservation will later reject. Without explicit selection, a
misbound source result is omitted with an advisory issue while other valid trials
remain importable.

A legacy analyzer trial with no `analysis.json` artifact is bound to the retained
aggregate only by what its trajectory proves `/app/analysis.json` held: a
`write_to_file` or `Write` call; a `run_command` whose entire command is one
`cat` with a quoted heredoc delimiter (`'EOF'`, `"EOF"` or `\EOF`) redirected to that path (either operand
order, no delimiter line inside the body) and whose observation reports
`The command exited with code 0.`; or a `view_file` of that path whose
observation shows every line (`Showing lines 1 to N` of `Total Lines: N`, lines
numbered 1 to N in order with no numbered line after N, `Total Bytes` equal to the reconstructed size). Each
recognized write or whole read-back replaces what earlier ones proved, even when
its content is not a valid report, so only the last binds. Any executed command or edit-tool call, whatever its exit status, that may have changed
the file clears every earlier proof: a redirect or `tee`, `sed -i`, `perl -pi`, `truncate`, `rm`,
`install`, `mv`, `cp` with the file as destination, `open(..., 'w')`, an `Edit` of the path, or any
command naming the file that does not plainly start as a read (`cat`, `head`, `tail`, `jq`,
`grep`, a `python` read with no write, dump, copy or non-read `open`, a source-side `cp`). The rule is a conservative heuristic: it leans toward dropping a proof, but an
unusual writer form it does not recognize can still slip through. An unquoted delimiter,
a trailing command, another or appended target, a command that did not exit 0, a
partial, misnumbered or wrong-size read-back, and generated writes such as
`python -c` without a complete read-back prove nothing, so those trials stay
quarantined as `analysis_invalid`.

## Configuration Reference

| Setting | Where | Default / value |
|---|---|---|
| `ApiSettings.dataset_catalog_root` | `services/api/src/ge_api/settings.py` | `~/HDD14TB/datasets/harbor-datasets` |
| `ApiSettings.dataset_envelope_root` | same | `~/HDD14TB/envelopes` |
| `ApiSettings.dataset_max_task_bytes` | same | 8 GiB per task; `GE_API_DATASET_MAX_TASK_BYTES` raises it for admission, catalog sync, curation and import; hidden from serialized settings |
| `ApiSettings.database_url` | same | no default; `GE_API_DATABASE_URL` names it. Shared development is Cloud SQL `ge-dev-pg`, opened in-process by the Cloud SQL Python Connector when `GE_API_CLOUD_SQL_INSTANCE` (and `GE_API_CLOUD_SQL_IMPERSONATE`) are set in the root `.env`; the URL then names only the IAM user and database, with no proxy or socket. Isolated development points it at the developer's own `ge_test_dev_<user>` on the local Postgres, which `mise run dev:db` creates and migrates (`.env.local.example`). `required_database_url` raises `DatabaseNotConfigured` at the first use (engine, share listener, Alembic) rather than at import, so the OpenAPI export still runs with no database. The former local default was a stale copy last written 2026-09-04; it is renamed `ge_retired_20260904` on the dev host. The local Postgres holds only `ge_test*` databases: test databases and each developer's isolated `ge_test_dev_<user>`, never the shared application data. |
| `ApiSettings.trial_artifact_snapshot_max_bytes` / `_max_files` | same | 2 GiB / 100,000 filesystem entries |
| Temporal frontend | `services/orchestrator` | `localhost:7233` |
| API | `services/api` | `127.0.0.1:8001` (`mise run dev`) |
| `GcpBatchSettings.{project,region,bucket,dataset_boot_images}` | `packages/ge-core/src/ge_core/config.py` | unset refuses `gcpbatch` at submit time |
| `GcpBatchSettings.kernel_boot_images` (`GE_GCPBATCH__KERNEL_BOOT_IMAGES`) | same | `{}` by default; required when a task sets `[metadata.ge] host_kernel_min` |
| `StorageSettings.bucket` (`GE_STORAGE__BUCKET`) | same | `general-envs-poc-20260824-cas` in the acceptance plans |
| Feed path | `hp_emit_completed.py` | `<root>/docs/inventory/completed.jsonl`, root default `/mnt/HDD14TB/datasets` |
| Catalog root for the datasets tools | `bin/harbor-catalog --root`, `bin/build-admission-receipt` | `<workspace>/harbor-datasets` |

## Operating Steps

Run on the build box, in this order, for one bundle `SLUG`:

```bash
# 1. Emit (or confirm) the completion record after the gate passes
python3 ~/Projects/plugins/plugins/harbor-portfolio/scripts/hp_emit_completed.py SLUG --hp-verify <hash>
python3 ~/Projects/plugins/plugins/harbor-portfolio/scripts/hp_emit_completed.py --backfill   # idempotent rescan

# 2. Refresh the bundle's task index without touching other lanes' bundles
/mnt/HDD14TB/datasets/bin/harbor-catalog build --dataset SLUG

# 3. Build the admission receipt (needs task-index.json from step 2)
/mnt/HDD14TB/datasets/bin/build-admission-receipt SLUG --domain <domain> --category <category> [--source-date YYYY-MM-DD]

# 4. Publish the entry (with its admission digest) into catalog.json; check is read-only
/mnt/HDD14TB/datasets/bin/harbor-catalog build --dataset SLUG --update-catalog
/mnt/HDD14TB/datasets/bin/harbor-catalog check

# 5. Platform side (stack must be up: the database GE_API_DATABASE_URL names, temporal :7233, api :8001)
# These are `ge-ingest` (services/api), not the `ge` authoring CLI.
uv run ge-ingest dataset-pipeline-sync            # registry <- catalog.json, prints active/blocked + catalog digest
uv run ge-ingest dataset-pipeline-list            # find the definition_id and its blocked_reasons
uv run ge-ingest dataset-pipeline-start <definition_id>
# or: POST /dataset-pipelines/sync ; POST /dataset-pipelines/{id}/runs {"force_add": false}

# 6. Trials
# <task_id> is the stored task's UUID (job-submit loads Task by UUID), not a slug or path
uv run ge-ingest job-submit <task_id> --agent <agent> --model <model> [--reasoning-effort <level>] --sandbox docker|gcpbatch [--project P --region R]
```

Rules that fall out of the code:

1. Never run a bare `harbor-catalog build` while other builders are active; it rewrites every `task-index.json` in the tree.
2. A bundle is admissible only with passing, non-empty, unique nop and oracle task sets inside the admitted inventory that each cover all real-agent tasks **and** three to ten real-agent trials (one to ten when every real-agent task allows an agent 8 hours or more) whose `environment_subtype` coverage matches the bundle's. Add trials to `verification.json` `runs[]` (kind `real_agent`, `trajectory_present: true`) and rebuild the receipt; the platform will not accept the receipt until `decision.status == "pass"`, except through `force_add` for execution-evidence blockers alone.
3. Any edit to the bundle after the receipt is built (manifest, task index, generator, task files) invalidates it: rebuild the receipt, then re-run the scoped catalog build so the catalog carries the new `admission.digest`, then re-sync.
4. `dataset_catalog_root` must contain the dataset path; anything resolving outside it is `catalog_path_forbidden`.

## State Snapshot (2026-09-02)

Verified by reading the working tree and the GCP project on the build box:

| Measure | Value |
|---|---|
| `catalog.json` datasets | 132 (122 `runnable`, 5 `generated`, 5 `blocked`; 73 carry an `admission` entry) |
| Feed | 143 lines, 121 unique slugs (120 with nop+oracle `passed`, 1 with oracle `failed`) |
| Admission across the 121 fed slugs | 34 `pass`, 14 `blocked` (all `execution_evidence:real_agent_incomplete`), 73 without a receipt |
| Platform stack on this box | postgres 5432, temporal 7233, api 8000 all **not listening**; config still points here |

Reported by the orchestrator's investigation on the same day but not re-derivable from this box's files: the platform shows 81 datasets loaded, and GCP Batch trials last ran 2026-08-30 (36 succeeded, 12 cancelled, 5 failed).

## Not Confirmed From Code

- "Loaded" is operator vocabulary, not a string in the schema; the durable state is a `dataset_pipeline_runs` row with `status = succeeded` and a canonical publication row.
- Whether any platform process tails `completed.jsonl` directly. Nothing under `services/` or `packages/` references it; the only reader found is `build-admission-receipt`.
- The uncommitted working-tree changes to `bin/harbor-catalog` (scoped `--dataset` inspection, `--update-catalog`, `admission` entries, catalog schema `1.1`) and `bin/build-admission-receipt` (task-index rows that lack admission fields are hydrated from `task.toml`) were read from the tree on 2026-09-02; they were not yet in a commit on the datasets branch `work/non-apex-conformance` at that time.

## Source follow-up — 2026-09-05

The registered publication workflow checks inventory/conversion/curation totals,
publishes and verifies, optionally starts image publication, then replays and
cleans up. Automatic image publication defaults off behind a versioned workflow
gate. When enabled, the detached child ID is `dataset-images/auto/<publication UUID>`,
so an earlier revision's open child cannot suppress a later revision's start.
The child inventories the catalog name, which resolves to its current publication
when inventory runs. Publication success alone does not establish image readiness.
The [image readiness runbook](../runbooks/dataset-image-readiness.md) explains
how to check.
The 2026-09-02 inventory and listening-port observations above remain historical;
this follow-up did not contact beast or recount the catalog.

## Admission evidence follow-up — 2026-09-07

Main commit `132cc378` (PR #246) accepts sampled nop/oracle evidence when each
passed evidence document names a non-empty, unique subset of admitted task IDs
covering every real-agent evidence task. Full-inventory coverage is not required.
Evidence digests and the separate real-agent admission checks still apply. This
updates the platform validator contract; the Stage 2 external receipt-builder
observations above remain the historical inspection, not a new builder audit.

## Per-task source builds (GE-265)

Task bundles explicitly opt in through `[metadata.ge] image_policy = "on_demand"`.
The dataset lane must package every local build context under the immutable task
bundle and regenerate admission evidence for those bytes. Ingestion and runtime
backfill promote the marker into nullable `tasks.runtime_image_policy`.
`dataset-images plan` and `verify` report source outputs as `build_on_run`; publishing
excludes those outputs. Image-only services still require registry mappings.
Terminal Bench 2 verified is the first dataset handoff, followed by Terminal Bench 4.
Cloud acceptance awaits the packaged bundles and compatible deployed runners.


## Protected CLI evidence storage boundary

Completed repair evidence must retain a finite primary `reward` dimension and
must pass the ordinary agent/verifier attempt classifiers before diagnostic
projection. Source job and selected analysis report JSON reads are capped at
32 MiB (or the smaller snapshot cap), reject special files/symlinks, and verify
frozen source SHA identities before any upload.

Retained originals use the existing object store by default. Optional
`GE_API_PROTECTED_EVIDENCE_STORAGE__*` settings select an existing alternative
store; neither a distinct bucket nor a new deployment is required. Store identity
is hashed for provenance, independently of sandbox access. Ordinary run routes
expose full evidence by default. Authorized legacy artifact reads also recover
retained originals without rewriting immutable import provenance. Agent access depends on task configuration, container mounts,
and injected credentials; worker-level object access alone proves no leakage.
This change does not delete originals or rewrite existing imported rows. Retained grading requests authorize and read the task manifest once for all root and step companions, then verify each selected file. Reports over 8 MiB remain available as truncated raw previews, while grading interpretation reports them as incomplete. They use the selected format’s companion errors only; an unreadable unused native rubric does not mark a complete RewardKit report incomplete. Backfill reads rubric companions through the pinned task version even when archive restoration changed its storage digest.
Ordinary unscoped/full imports retain their existing behavior. Explicit
existing-publication evidence defaults to full display evidence; numeric
projection remains an explicit legacy opt-in.

## The run folder (451)

The trace catalog stays closed: five named kinds, plus outputs from the retained manifest. That
left most of a run unreachable (4 of 34 shipped files for job `55380b97`), and people who
collect results for training need the whole tree. Four routes now expose it:
`GET /trials/{id}/files` lists it, `/files/content?path=` previews one text file,
`/files/download?path=` serves one file whole, and `/files/archive` streams the folder as one
`tar.gz`.

Since STA-958, the download and archive check the caller's prepaid credit after folder
authorization and meter bytes sent under that same organization.
[Transfer metering](../adrs/adr-0048-per-user-transfer-metering.md)

The folder is the submitter's and an admin's only (`viewer_owns`), decided before any tree is
fetched. It is narrower than trace visibility on purpose: a public benchmark trial shows its
traces to everyone, while the folder holds `config.json`, sessions and logs, which is the run
configuration the trial detail route redacts for other viewers (PR 445 review).

The folder is Harbor's own job directory, `jobs/<job>/`: its top-level files, this trial's
tree, and `harbor.log`. It is never the storage root above that directory, which holds
`handle.json` and the attestation state (`evidence/.harbor-state-*/hmac.key`); sibling trials
and dotfiles are not listed either. A requested path is matched by equality against the
generated listing, so a path the walk did not produce never reaches the filesystem, and every
open goes through the same descriptor-relative, `O_NOFOLLOW`, owner-checked reader as the
catalog. Every byte served is scrubbed, including each archive member, by the run's saved keys'
exact values as well as token shapes since 2026-11-15 (`run-submission.md`).

A requested path is parsed straight into an entry (a job file, or a file under this trial's
directory; no empty, dot or hidden segment), so one read does not walk the folder. Only the
listing and the archive walk it.

A file is previewable when its media type is text or its first 8 KiB decode as UTF-8 without
a NUL (`.jsonl` and extensionless logs have no useful media type). Previews serve the last
4 MiB. Two kinds of file are listed but never served, marked `downloadable: false`: a binary
above `MAX_OUTPUT_MEMBER_BYTES`, which cannot be scrubbed in memory, and any compressed
container, known by its suffix (`file_scrub.is_archive`) or by its magic bytes whatever it
is named, because a secret inside one is invisible to a scrubber reading its bytes. `.lz4`
joined that rule on 2026-10-31, on every page and lane that lists run files. The classify and
scrub code lives in `ge_cli_core.file_scrub`, shared with a plugin run's staging. A path is
served verbatim, so a name the scrubber would change is never listed at all. A declared output archive stays
reachable member by member through the Outputs catalog, which scrubs each member. A declared
file over `MAX_OUTPUT_MEMBER_BYTES` that the rule above serves (text) is listed there with
`previewable: false`, and `open_artifact_download` streams it through the run folder's own
`_run_entry_download` to whoever may read the trial (`trial_readable_to`), not only the
submitter or an admin (2026-12-25). Outputs decides this from the file's name and first 8 KiB,
while the manifest listing below decides by name alone, so Outputs can offer a file the run
folder lists as unservable. The catalog names what it will not serve, marks it `downloadable: false` and serves
no byte of it: a binary or compressed declared file over the cap, a file over its read bound
(`MAX_SOURCE_BYTES`, and `MAX_OUTPUT_ARCHIVE_BYTES` in a stored phase tree's `trial_slice`), a
member over the cap or named as a container, and, by its own name alone, an archive over
`MAX_OUTPUT_ARCHIVE_BYTES`, over another scan limit or unreadable. The Outputs mark reads
`no download here`.

### Listed from the manifest (452)

A shipped tree is a content-addressed layer manifest in the lane bucket, and that manifest
already carries every path, size and mode (a 10 KB object for job `55380b97`'s 34 files). So a
batch trial's listing is one small object read: `list_run_files_from_manifest` resolves the
phase digest through `job_output_reference`, reads and verifies the manifest, and projects the
rows. No walk, no file opens, no `MAX_RUN_FILES` cap, and the tree itself is never fetched --
the download and preview routes still fetch and scrub the one file they serve. A worker-local
tree still on disk (the Docker lane, before it ships, or any lane's tree this host still
holds) has no manifest and keeps the bounded walk below. A docker job's shipped tree (457) is
listed from its manifest exactly like a batch job's, on a host that does not hold its folder.

Without opening a file, a manifest row decides `previewable` from its path: a text media type,
or a suffix in `_TEXT_SUFFIXES` (`.jsonl`, `.log`, `.yaml`, an extensionless name, and the
rest). Since 2026-11-02 that list holds `.patch`, `.diff` and `.sql`. A verifier's `model.patch`
and `answer.sql` are text: a host's byte sniff previewed them, but their shipped tree listed them
as binary, so their records dropped them. That is looser than sniffing, which is safe because the content route opens the real
file and applies the real checks, so a row that says previewable and turns out to be binary
fails closed with 404 rather than serving unscrubbed or compressed bytes. It is also stricter
in one direction: magic bytes are invisible to it, so a compressed container named `.txt` is
offered here and refused on read. `downloadable` is the same rule plus the size cap and
`trial_slice`'s own caps -- a file the slice would not fetch is listed and marked not
downloadable rather than dropped. A manifest carries no modification time, so `modified_at` is
null on these rows.

The listing is `{files, truncated, directories}`. With no `directory` parameter it is the whole
folder, as before. With `directory=`, it is that directory's own files plus its child directory
names, and the page expands one directory at a time. A manifest-backed directory answer has no
file cap; only the whole-folder answer stops at `MAX_RUN_FILES` and says `truncated`, so one
response stays bounded. On the walk, a directory request is one scan of that directory
(`_run_directory`): the rest of the tree is never walked, the file cap applies to that directory
alone so a huge early directory cannot hide a later one, a directory outside this trial's tree
or one that does not exist answers empty, and the page shows a cut notice inside the directory
it applies to. The deepest directory the routes accept offers no child directory, and says
it is cut instead. For a manifest-backed tree `truncated` is false unless something of this
trial's is genuinely left out: a sibling trial's cut path never counts, and a directory answer
is cut only by a path cut somewhere under it. A manifest object absent from the bucket is a
miss, as the retained-output resolver rules, so the request falls through to the walk; a
corrupt or oversized one is still 503. For the whole-folder walk, enumeration is a bounded scan that
stops one name past `MAX_RUN_FILES` (5,000), so a huge directory is never read to its end, and
it goes 16 directory levels deep. Every entry looked at, directories included, counts against a
visit budget, so empty directories cannot stall it. `truncated` says when any limit cut it, when
a subtree could not be read, or when a name was skipped because it is not valid UTF-8 --
`os.scandir` yields surrogates for undecodable bytes, and serializing one would be a 500. A file
the reader refuses (world-writable, a broken link, an unsafe mode) is still listed, marked
`downloadable: false`, instead of vanishing from the folder.

The page offers the folder only to a viewer the trial is not redacted for. A name with a
backslash or a control character is never listed or packed: to a Windows extractor a backslash
is a path separator. The archive is never silently short: a file that was cut, not served, or
refused by the reader's safety check is named in an `OMITTED.txt` member. An archive whose
scrubbed content would pass `MAX_RUN_ARCHIVE_BYTES` (1 GiB) is refused with 413 before a byte
is sent: `open_run_folder_archive` sizes every scrubbed member first, then streams the tar.gz
as it reads each file again (SN-U7). The tar and gzip framing now comes from
`ge_core.tar_stream` and is shared with [task bundle downloads](task-bundle-downloads.md).
The download holds no temporary file. It still costs
the API a thread per download; ticket 452's later layers would build it once into the bucket
and serve it by signed URL.

For a batch trial the API holds that trial's slice of the bucket tree, so the archive is the
job's files plus this one trial. A multi-trial job is downloaded one trial at a time.

### The agent phase folder (#2281, 2026-11-18)

A split-phase gcpbatch job ships two trees, and the run folder reads the grader's first
(`run_outputs._PHASE_ORDER`). When the agent phase's source image build fails,
`ge_core.harbor.source_environment` writes `image-build-<role>.jsonl` into the agent tree's
trial folder, beside `exception.txt`. The grader then regrades that trial under a new name and
fails with `RegradeError`. The indexed trial is the grader's, and its folder holds no build log
(job `c6f11ee3`, trial `589eafc6`).

The four run folder routes therefore take `phase=agent`, which reads the agent tree's folder for
the trial the grader regraded. That folder's name is the basename of Harbor's own
`config.source_trial.path` in the trial's `harbor_payload` (`trial_artifacts.regraded_source`),
and the routes resolve it with `phases=("agent",)`. The choice answers 404 when the trial names
no source trial or the job shipped no agent tree (`agent_phase_source`). It also answers 404 when
the shipped agent tree is missing from storage. That case passes `output_dir_copy=False`, because
a split job's `output_dir` is the grader tree and could hold a same-named folder. Any other `phase` value
is a 422, from the routes' `RunFolderPhase` pattern built on `AGENT_PHASE`. A downloaded file's
name carries `agent-phase`, because job-level files such as `harbor.log` sit at the same path in
both trees. Only the run folder's readers (`trial_artifacts.owned_run_folder_trial`:
`visibility.viewer_owns`) may use it, on the routes and in plugin staging alike, and its files pass
the same scrubber, which masks the run's exact credentials and then token shapes. The one exception is
the log a task names: the trace routes read that file from this folder for whoever passes
`job_logs_readable_to` and `trial_evidence_allowed` on the exact `(job_id, trial_id)` pair (for both the retry and the
graded or `proven_source_identity`-verified persisted source trial on a regrade, never from retry `external_ref` alone
and never campaign-board or public-task trace grants; 2026-12-26, STA-1624; "What a team run shows" in [the console note](ui-lab-consoles.md)).

`TrialDetail.agent_phase_folder` is true when the viewer owns the trial, it may be analyzed
and `agent_phase_source` finds the folder; the trial page and the task workbench's **Outputs**
tab (`run-folder.tsx` `shouldOfferAgentPhaseFolder`; the draft workbench has no run folder)
then show an **agent phase folder** below the run folder. `GET /trials/{id}/files/build-logs`
lists, for the same readers, every
file named `image-build-*` (`trial_artifacts.IMAGE_BUILD_LOG`, which `RECORDED_PATHS` also
uses) directly in the trial's folder and in its agent phase folder, each with the `phase` that
serves it. When either tree's lane storage is unreachable or its credentials cannot be masked,
the whole list is a 503, because a partial list would look complete. A tree whose stored copy
is gone adds no rows, because the routes answer 404 for it and no retry could bring the log back.

`RunGroupRead.root_error_trial_id` names the indexed trial whose evidence supplied the failed
execution's `last_error`, and `root_error_task_id` the task that execution ran.
`run_group_failures.failure_trials` links each failed child's trial by matching its stored attempt
message or exception detail to `last_error`, from one read of the attempts' text: the only
trial when a job has one, none when several attempts disagree (never another attempt's log).
The child read carries the stage and reason stored on the same job row as `last_error`
(`failure_stage`, `failure_reason`), so benchmark Runs tabs render a trace rather than a bare line:
the failed task, its stage and reason, the reason's sentence, and the stored failure text. The
group's submitter and admins get **Download verifier log** for a grader failure, which fetches
the failed trial's `verifier/test-stdout.txt` from its run folder; an agent failure offers
none. A role that withholds trial data blanks these fields with the rest of the child's
trial-derived values. Benchmark Runs tabs show a
**Build log** button under the red failure to the group's submitter and admins, and the button
lists those logs with View and Download. A regrade of a trial from another job is not covered,
because its source tree belongs to that other job.

A finished trial's projected transcript (the 181 re-fold) is a `trial_transcript_projections`
row (SN-U7b, migration `3b8d5f2a6c1e`): the live stream parses the transcript as the run
goes, and its close stores the row; a trial nobody watched is projected once on its first
view under `PROJECTION_SLOTS` (two per process) and stored. The row carries
`TRANSCRIPT_PROJECTION_VERSION` (2, migration `7c2d4e8a1b6f`); a row from an older fold is a
cache miss, so the next view recomputes and replaces it when the source artifacts still resolve and the current fold produces a document; otherwise a stale document, when it has one, is served. The fold feeds every physical line,
including blank ones, because the projector treats an empty line as a paragraph break; the
live tail and the stored fold therefore agree on Cline's warning paragraphs. Ingest never
folds a transcript. Every fold is masked with the run's exact credential scrubber
(`job_logs.run_scrubber`) before it is returned or stored, and a stored row is
masked again on every read, since rows an earlier first view kept had only the shape-based
scrub (`test_a_row_stored_unmasked_is_masked_when_read`, deleted in STA-107); when that scrubber
cannot be built, the projected-transcript route answers 503, a local-lane stream close
shows the sealed document without a fold, and a batch close withholds the document too,
since it scrubs that with the same scrubber. A row with no document
records that the trial is not eligible. A stored document stands; a later document replaces a
not-eligible row (`test_a_later_projection_replaces_a_not_eligible_row`, deleted in STA-107), and a bucket
outage while projecting stores nothing, so the next view projects again
(`test_a_bucket_outage_while_projecting_leaves_no_row`, deleted in STA-107). The projected-transcript route and
both stream closes read the row, so no page view parses a transcript again.

## Local bundle cache ceiling (2026-09-29)

Trial pages decide regrade eligibility from `task.toml` alone
(`stored_task_regrade_reasons`), not a bundle copy. The bundles that execution
still needs on disk are the local Docker lane's (its jobs and gates), and they are
bounded: `bundle_cache_max_bytes` (16 GiB) and `bundle_cache_max_files` (500,000) in
`ApiSettings`. A remote lane's draft gate checks the revision's Harbor digest and task
identity from the stored manifest (`gate._check_draft_identity` over `parse_view`) and
writes nothing; draft quality checks are local-lane work and are
refused on a remote lane (SN-U6, Q-SN5). Where the deployment allows no local lane (the
hosted VM), `POST /trials/{id}/analyze` answers 409 with `RunnerSettings.lane_refusal`'s
reason and `analysis-readiness` reports it as `blocked_reason`, so no analysis job is
stored for a queue no worker polls (2026-10-05). After preparing a local job
the worker evicts the least recently used bundle directories under `bundle_root`
(`evict_bundles`; a cache hit touches the directory's mtime) and never one that a
pending or running job's config names.

## Dev requesters (2026-09-25)

Dataset activities check `Principal(user_id=..., role=...).is_admin`, which is true for `admin` and `dev`, so a dev can request the same publication steps the owner can.

Outside `local`, only the owner starts a dataset pipeline: classification spends the owner's taxonomy OpenRouter key, or the owner's saved key behind the gateway settings ([ADR-0087](../adrs/adr-0087-classification-through-the-gateway.md)). `POST /dataset-pipelines/{id}/runs` answers 403 for anyone else, and the orchestrator's activity context refuses a queued run whose requester is not the owner (`dataset_requester_not_owner`).


## Runner preparation (2026-10-01)

API startup binds the trusted Temporal runner-publication verifier before capability probes.
`get_services` retains the same binding for injected services.
Readiness can then adopt a verified runner publication before admitting the separate toolchain hold.

Evaluation jobs complete dataset-image publication and frozen sandbox-image preflight before their separate `runner_image` hold. The new `RunnerImageWorkflow` serves a dedicated runner queue and builds the provider toolchain, not the task images or taxonomy artifacts described here.

## Long-horizon threshold (2026-10-02)

The 8 h `[agent].timeout_sec` threshold that admits a long-horizon dataset on one
real-agent run is `LONG_HORIZON_AGENT_TIMEOUT_SEC` in
`ge_api/services/dataset_admission.py`. Admission is its only reader since 2026-11-12:
until then a launch read the same constant to turn continue-until-budget on, which is
now each task's own `[metadata.ge]` key ([task.toml](../schemas/task-toml.md)).

Owner-confirmed terminal-run deletion removes stored transcript projection rows with the selected trials' rewards and criterion results. The projected-transcript route checks the owning job's purge tombstone before reading a cached document; a stale cache row cannot reopen the transcript to either its owner or public-task readers. Trial identity and audit history remain retained.

## Skill2Env integration (2026-10-01)

Skill2Env was a private task-authoring path, separate from dataset publication, and was removed on 2026-11-21 (see [Skill2Env](skill2env-authoring.md)). Its worker terminalization is gone. A run of a generated task that still awaits security approval reaches neither a visitor nor every signed-in account (`run_visibility.py`). Dataset catalog publication and retained evidence projection keep their existing path.

The runner port keeps the optional `RunnerPhaseAdmission` protocol, whose `for_phase_admission` the worker binds to a job's committed VM reservation before launch (`ge_worker/service.py`). It was added for registered task-creation runners, and no runner implements it now. Dataset trial execution and the admission receipts described above are unchanged; a generated Skill2Env task still enters the ordinary Harbor task path.

## Compute usage metering (2026-10-18)

`ports/runner.py` gains the record-only `RunnerLaunchMetering` port (`LaunchRecord`, `PhaseEnding`). The month close's `billing_export_table` setting left the API settings in STA-1061 slice 1.17 (`compute-usage-metering.md`).
