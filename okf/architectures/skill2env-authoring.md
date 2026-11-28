---
type: architecture
title: Skill2Env private task conversion (removed)
description: "Removed 2026-11-21: the Skill2Env conversion, its API and its runners are gone; this tombstone says what went and what stays for tasks it already generated."
status: deprecated
tags:
- skill2env
- authoring
- harbor
- security
- portfolio
- retired
sources:
- resource: services/api/migrations/versions/20261121_skill2env_retire_live_jobs.py
- resource: services/api/src/ge_api/services/generated_task_receipts.py
- resource: https://github.com/NVlabs/Skill2Env/tree/3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91
- resource: https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/engine.py
- resource: https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/services/api/src/ge_api/services/skill2env.py
- resource: services/api/src/ge_api/services/review.py
- resource: services/worker/src/ge_worker/main.py
- resource: https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/runtime.py
- resource: packages/ge-core/src/ge_core/plugins/__init__.py
- resource: https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/contracts.py
- resource: https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/_upstream/UPSTREAM.md
- resource: https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/sources.py
- resource: packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py
- resource: packages/ge-core/src/ge_core/adapters/factory.py
- resource: services/api/src/ge_api/db/schema_revision.py
- resource: services/api/src/ge_api/main.py
- resource: okf/architectures/security-threat-model.md
- resource: services/api/src/ge_api/plugins/__init__.py
- resource: packages/ge-core/src/ge_core/adapters/local_runner.py
- resource: web/src/app/(app)/tasks/[id]/workbench.tsx
verified:
  - by: "codex/harbor-analyze"
    at: "2026-10-12T19:25:00Z"
    details: "Dependency-only: the control-plane storage allowlist adds scoped Harbor Analyze staging and local execution sites; Skill2Env entries are unchanged."
    method: "Read the allowlist diff and this note's transient intake staging claim; no Skill2Env behavior changed and the full note was not reverified."
    status: unknown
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
  - by: "codex/benchmark-grading-artifact-review"
    at: "2026-10-12T15:14:00Z"
    details: "Oversized grading reports retain raw truncated previews; disappearing local step directories preserve root artifact discovery."
    method: "Dependency-only: compared artifact listing and read changes with Normal Harbor runs and output collection; conversion and hosted execution were not re-verified."
    status: unknown
  - by: "codex/benchmark-grading-evidence-review"
    at: "2026-10-12T14:44:00Z"
    details: "Added component coverage for invalid-evidence warnings and preserved reported dimension scores when a criterion ID has the same spelling."
    method: "Dependency-only: read Normal Harbor runs and output collection; inspected the shared verifier warning and its component tests. Conversion and hosted execution were not re-verified."
    status: unknown
  - by: "codex/benchmark-grading-evidence"
    at: "2026-10-12T13:44:03Z"
    details: "The shared verifier panel now displays retained explanations and explicit report-read errors while preserving scalar scores and validity distinctions."
    method: "Dependency-only: read Normal Harbor runs and output collection against the verifier panel changes; conversion and hosted workflows were not re-verified."
    status: unknown
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T13:20:00Z"
    details: "Attestation only (GE analyze, 2026-10-12): workbench.tsx renames a button, client.ts reads job_id on a trial and hooks.ts returns it; nothing here describes them."
    method: "Dependency-only: Searched the body for Analyze, job_id and trial links: the one hit is Harbor analyze in the audit paragraph, unchanged. Not re-read otherwise."
    status: unknown
  - by: "claude/import-archives"
    at: "2026-10-12T13:42:28Z"
    details: "Import archives (2026-10-12): named only because security-threat-model.md changed one sentence about repository imports and nested archives."
    method: "Dependency-only: searched the body for archive, credential check, check_upload_secrets and threat; its archive passages are the grader archive and local project archives, not the upload credential check. The note was not otherwise re-read."
    status: unknown
  - by: "claude/test-session-autoflush"
    at: "2026-10-12T01:33:52Z"
    details: "Dependency only (test session autoflush, 2026-10-12): test_run_groups_api.py and test_durability.py, which this note lists as sources, changed in test setup only (a flushing import and one flush). No sentence here is changed."
    method: "Dependency-only: Checked that the note names the two files only in its source lists; the note was not re-read."
    status: unknown
  - by: "claude/main-suite-red"
    at: "2026-10-12T11:00:31Z"
    details: "Attestation only (main's suite, 2026-10-12): the allow-list row, the sandbox preflight stub, the owner-preview assertion and the purge-audit id order are test-only changes; no behaviour this note describes changed."
    method: "Searched the note for confirm_task_delete, is_transient, preview expired, purge and sandbox_preflight; the hits are source-list paths and passages about purges that these test edits do not touch. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T17:58:09Z"
    details: "Attestation only (upload sessions, 2026-10-11): main.py mounts the uploads router and the threat-model row names session finalize among the checked paths; nothing this note describes changed."
    method: "Read the main.py diff (one router include) and the threat-model row; Skill2Env intake and mint are unchanged."
    status: pass
  - by: "claude/alembic-head"
    at: "2026-10-12T10:20:00Z"
    details: "Attestation only (ALEMBIC_HEAD, 2026-10-12): schema_revision.py now names b7d2e9f4c1a6, the public_inputs migration PR 827 added last; no text here changes."
    method: "Searched the body for ALEMBIC_HEAD, schema_revision, schema revision and Alembic head: no passage names the runtime revision. Not re-read otherwise."
    status: pass
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T09:07:32Z"
    details: "Task storage unreachable (2026-10-12): the receipt-gated execution paragraph says a store outage while a launch reads the creation receipt (skill2env.runnable_generated_tasks, under task_storage_reachable) answers 503 with a retry message."
    method: "Read that sentence against skill2env.runnable_generated_tasks, services/task_storage.py and main._task_storage_unreachable. Searched the rest of the body for admission_view, 503 and TransportError; the one other 503 hit is Skill2Env's own upstream limit, unrelated. The rest of the note was not re-read."
  - by: "claude/runs-across-versions"
    at: "2026-10-12T03:55:07Z"
    details: "Attestation only: run_visibility.py adds task_versions, and task_graded_run_count counts the runs of every version sharing the task's org/name; job_visible_to is unchanged."
    method: "Searched the body for visible, run_visibility, graded run and run count; the one hit (history reads remain visible) is about revalidation, and no passage describes the graded-run count."
  - by: "claude/task-delete"
    at: "2026-10-12T03:59:31Z"
    details: "Attestation only: main.py mounts one more router (task_deletion). Read the owned-deletion paragraph against services/owned_run_deletion.py: unchanged; the new task delete calls preview_owned_deletion and delete_owned_runs as they stand."
  - by: "claude/batch-gpus-per-task"
    at: "2026-10-12T03:53:57Z"
    details: "Attestation only (gpus per task, 2026-10-12): run_group_lanes.py adds gpus to the gcpbatch lane row's per_task_kwargs; nothing this note describes changes."
    method: "Searched the body for per_task, execution plan, lane row and gpus; no hits."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T02:40:00Z"
    details: "Attestation only (in-app plugins, 2026-10-11): harness_releases.py adds helper members to codex's release row; the stores-nothing allowlist gains the plugin entrypoint; test_migrations lists plugin_settings.agent_options; pyproject's comment names run-analysis. Nothing this note describes changed."
    method: "Searched the body for harness release, allowlist, migration, codex and pyproject: Skill2Env reads codex's pinned row and listing, not the release artifact, and names none of these."
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:51:35Z"
    details: "Attestation only: gcpbatch grades a task Harbor cannot regrade in place (new job column, sandbox kwarg and handle schema 6) instead of refusing it. Nothing this note describes changes."
    method: "Attestation only: searched the body for [[steps]], multi-step, shared mode, environment_mode, sandbox columns, environment_kwargs, regrade, grader phase and schema heads; its body mentions regrade only as dependent evidence a deletion refuses (line ~468), which does not change. Not re-read otherwise."
  - by: "claude/import-fanout"
    at: "2026-10-12T00:49:44Z"
    details: "Attestation only: TM-29 in the threat model now says an import reads up to 8 folders at a time on the import queue. Nothing this note describes changes."
    method: "Attestation only: searched this note for repository imports, the import queue, the control queue and TM-29; its body names no repository import, import queue or TM-29, so no sentence rests on the change. Not re-read otherwise."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T20:02:21Z"
    details: "Run again (2026-10-11): attestation only. main.py mounts the rerun router and test_migrations names the new head 7c2e4b9d1f30; nothing this note states about Skill2Env changes."
    method: "Searched the note for main.py and migration; not otherwise re-read."
    status: pass
  - by: "claude/repo-import-owner-trust"
    at: "2026-10-11T22:00:00Z"
    details: "Attestation only (trust removal, 2026-10-11): web/src/data/client.ts and dataset-client.ts drop can_trust/canTrust from run readiness; searched the body for run_readiness, trust and canTrust, and it names none."
    method: "web/src/data/client.ts and dataset-client.ts drop can_trust/canTrust from run readiness; searched the body for run_readiness, trust and canTrust, and it names none."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T16:46:01Z"
    details: "Attestation only (selection runs, 2026-10-11): web/src/data/dataset-client.ts adds fetchOwnTaskPage and hooks.ts adds useOwnTaskRows, the paged My tasks reads; nothing this note describes changed."
    method: "Read the dataset-client.ts and hooks.ts diff against origin/main; both add one read for the caller's own task versions and change no existing function."
    status: pass
  - by: "claude/github-callback-origin"
    at: "2026-10-11T23:30:00Z"
    method: "Attestation only (GitHub callback per origin, 2026-10-11): services/api/openapi.json adds an optional callback query parameter to GET /repo-sources/github/start and POST /custom-benchmarks/{benchmark_id}/prompts/pull-request/start. Searched the body for callback, github/start, pull-request/start, redirect_uri and authorize; the one match is lock callbacks, and no passage describes those routes. Not re-read otherwise."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-10T21:50:07Z"
    method: "Attestation only (server credential check, 2026-10-10): services/api/openapi.json adds an optional repeatable allow query parameter to POST /bundles and POST /skill-overlays. Searched the body for /bundles, skill-overlays, --allow, credential and ge push; none describes those routes' parameters or a credential check. Not re-read otherwise."
  - by: claude/benchmark-prompts-workspace
    at: '2026-10-11T18:30:00Z'
    method: 'Attestation only (prompt workspaces, 2026-10-11): main.py registers the prompt_workspaces router; searched the body for main.py, router and include_router, and no passage names the API''s routers.'
    status: pass
  - by: claude/run-readiness
    at: '2026-10-11T00:43:49Z'
    method: 'Attestation only: the threat model''s TM-28 row changes only its bundles.py line citation and gains a stamp on the push repoint. Searched this note for bundles, repoint and TM-28; none describes them. Not re-read otherwise.'
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T02:00:00Z"
    method: "Attestation only (shared task table, 2026-10-10): web/src/data/client.ts and dataset-client.ts add an optional run_readiness to the task read and CorpusTask. Searched the body for taskReadWireSchema, CorpusTask and run_readiness; no claim names them. Not re-read otherwise."
    status: pass
  - by: "claude/import-queue"
    at: "2026-10-11T03:10:00Z"
    method: "Attestation only: TM-29 in the threat model now records repository imports on their own queue (import_task_queue, the worker's imports scope). Searched this note for the control queue, repository imports and TM-29; its import wording is Skill2Env output import, which runs as a job kind on the run queue, so no claim here changed."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    method: "ge-analyze (2026-10-10): the upload-slot sentence names analysis uploads, which now take a round, run group or jobs (routers/analyses.py holds the slot); searched the body for Alembic, analysis and router claims, and main.py's router list, schema_revision.py and the table exports move nothing else here."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Task orgs: the generated-task paragraph now says the first mint claims the per-owner org, read against mint_task_from_revision calling org_refusal on its new-task branch; no other passage changes."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T01:30:00Z"
    details: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): jobs.py's regrade route and bounded_tree_digest changed; nothing this note describes changed."
    method: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route, no longer served and CATALOG_FRESH; no claim rests on the changed code. Not re-read otherwise."
    status: pass
  - by: claude/security-gaps
    at: '2026-10-10T23:33:14Z'
    method: 'Attestation only, for threat-model rows TM-28 and TM-29. Skill2Env generation (skill2env.py:547) calls mint_task_from_revision with base_task=None and no draft base, so it takes the new-task branch (review.py:483-490), which refuses any org/name already in use; TM-28 cannot supersede through it. Skill2Env generation does reach TM-29: _enqueue_generation writes a pending JobSubmission, and the dispatch_start_workflows activity on the control queue starts its JobWorkflow, so saturated control slots leave conversions pending. No sentence in this note changes.'
    status: pass
  - by: claude/regrade-judge-only-credential
    at: "2026-10-10T22:55:00+00:00"
    method: "Attestation only (regrade judge-only credential, 2026-10-10): web/src/data/client.ts's requestErrorDetail gains a Grading retry subject; searched the body for regrade, retry-grading, requestErrorDetail, error detail and credential selection; no claim rests on the changed code. Not re-read otherwise."
    status: pass
  - by: codex/skill2env-creator-diagnostics
    at: "2026-10-10T17:33:51.605241+00:00"
    method: "Scoped diagnostics follow-up: read generate_candidates exception, cleanup and inventory paths against native-login masking. Read native failure extraction and creator wrapping against private-source regressions: host logs contain only trusted code/type, numeric HTTP status and fixed classification; arbitrary exception and transcript text is excluded. Candidate reason codes stay generic. No other passage re-verified and no successful hosted creation claimed."
    status: pass
  - by: codex/skill2env-hosted-acceptance
    at: "2026-10-10T15:43:48.651917+00:00"
    method: "Scoped hosted fixes: read generator ownership, Batch credential transport and the Terraform output-prefix grants against the added passages. The prior live run exposed auth in Batch agent logs and failed output publication with GCS 403. Regression checks and a fresh hosted retry are recorded separately; no whole-note or hosted-success attestation."
    status: pass
  - by: "claude/github-app-repo-sources"
    at: "2026-10-10T14:40:00Z"
    method: "Attestation only (repo sources, 2026-10-10): services/api/src/ge_api/main.py registers the repo_sources router and adds /repo-sources to the private-cache paths. Searched the body for main.py, routers, private-cache paths and no-store; no claim names what changed. Not re-read otherwise."
    status: pass
  - by: "codex/skill2env-docs-consolidation"
    at: "2026-10-10T13:50:46.220869+00:00"
    method: "Conflict repair: compared main note bodies and coverage at eda2f56c2 with the prior base; retained the shared-note changes and moved the upload-slot contract into the single Skill2Env specification. Read upload_slot, Skill2Env image readiness and production registry resolution; restored the hosted security acceptance checklist from the original runtime guide. Local diagnostic image evidence remains separate from hosted proof. No fresh hosted run or whole-note re-verification."
    status: pass
  - by: codex/skill2env-docs-consolidation
    at: '2026-10-09T20:44:11.278535+00:00'
    method: 'Canonical filename and project artifact contract: checked incoming links and metadata, and read task_config.py plus the project authoring prompt. Supplied projects retain post-solver project.tar through verifier.collect; extraction is required inside the separate grader. Original impact behavior is unchanged. This scope does not re-verify other retained passages. Earlier scoped documentation consolidation: checked the union of the twelve original coverage/source mappings; read retained contracts against the source notes and current request, archive, lifecycle and receipt code; checked rewritten links. Review corrections checked the direct evidence anchor, standalone CLI refusal, creation world probe and phase account defaults against current sources. Dated local evidence is preserved separately from current hosted status. No new hosted execution is attested.'
    status: pass
  - by: "codex/t95-publication-fence"
    at: "2026-11-28T22:38:34Z"
    details: "OpenAPI description changed only for the dataset pipeline start operation; the retired Skill2Env routes remain retired."
    method: "Searched the tombstone note for the dataset pipeline endpoint and operation name; no matching claim was found. The OpenAPI diff changes only an unrelated operation description and adds no route or schema. The rest of this note was not re-read."
    status: unknown
stale_after: '2027-01-01'
related:
- okf/architectures/security-threat-model.md
- okf/architectures/two-vm-gcp-batch.md
- okf/architectures/temporal-orchestration.md
- okf/datasets/custom-benchmarks.md
- okf/architectures/ui-lab-consoles.md
- okf/architectures/harbor-fork-chain.md
depends_on:
- okf/architectures/content-addressed-storage.md
implements: []
supersedes: []
covers:
- packages/ge-core/src/ge_core/plugins/**
- services/api/src/ge_api/plugins/**
- services/api/src/ge_api/db/tables/skill2env.py
- services/api/src/ge_api/services/owned_run_deletion.py
- services/api/src/ge_api/routers/owned_run_deletion.py
- services/api/migrations/versions/20261001_skill2env.py
- packages/ge-core/tests/test_image_sources.py
- packages/ge-core/src/ge_core/harbor/image_sources.py
- packages/ge-core/tests/control_plane_allowlist.toml
- packages/ge-core/src/ge_core/plugins/__init__.py
- pyproject.toml
- packages/ge-core/tests/test_gcp_batch_runner.py
- images/batch-runner/Dockerfile
- infra/gcpbatch/skill2env-runtime.md
- packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py
- packages/ge-core/src/ge_core/config.py
- packages/ge-core/src/ge_core/deployment_switches.py
- packages/ge-core/src/ge_core/gcp_batch/client.py
- packages/ge-core/src/ge_core/gcp_batch/placement.py
- packages/ge-core/src/ge_core/gcp_batch/machine_types.py
- packages/ge-core/src/ge_core/gcp_batch/quota_fit.py
- packages/ge-core/src/ge_core/gcp_batch/testing.py
- packages/ge-core/tests/test_build_batch_runner_image_script.py
- scripts/build_batch_runner_image.py
- packages/ge-core/src/ge_core/adapters/factory.py
- packages/ge-core/tests/test_config_factory.py
- services/api/src/ge_api/db/tables/run_purges.py
- services/api/src/ge_api/services/run_purge.py
- services/api/tests/test_skill2env_evidence.py
- services/api/tests/test_skill2env_683_feedback.py
- services/api/src/ge_api/services/dataset_reads.py
- services/api/src/ge_api/services/dataset_leaderboard.py
- services/api/src/ge_api/db/schema_revision.py
- services/api/src/ge_api/db/tables/__init__.py
- services/api/src/ge_api/routers/custom_benchmarks.py
- services/api/src/ge_api/services/custom_benchmarks.py
- services/api/src/ge_api/services/forks.py
- services/api/tests/test_skill2env_benchmark_feedback.py
- services/api/tests/test_skill2env_fork_feedback.py
- services/api/src/ge_api/services/run_visibility.py
- services/api/src/ge_api/services/trial_artifacts.py
- services/api/src/ge_api/services/trial_policy.py
- services/api/src/ge_api/services/visibility.py
- services/api/tests/test_cli_credentials.py
- services/api/tests/test_migrations.py
- services/api/tests/test_no_local_task_data.py
- services/api/tests/test_api_second_wave.py
- services/api/src/ge_api/services/run_group_retries.py
- services/api/openapi.json
- services/api/src/ge_api/main.py
- services/api/src/ge_api/services/jobs.py
- services/api/src/ge_api/services/trial_analysis.py
- services/api/tests/test_owned_run_deletion_feedback.py
- services/api/tests/test_skill2env_portfolio.py
- services/api/tests/test_skill2env_684_retention.py
- services/api/tests/test_skill2env_review.py
- services/api/src/ge_api/plugins/__init__.py
- services/worker/src/ge_worker/service.py
- services/worker/src/ge_worker/settings.py
- services/worker/tests/test_durability.py
- services/worker/tests/test_runner_policy_configuration.py
- services/worker/tests/test_runner_selected_policy.py
- services/worker/tests/test_runner_preparation_capacity_recovery.py
- services/worker/tests/test_runner_preparation_phase_boundary.py
- services/worker/tests/test_runner_preparation_vm_slot.py
- services/worker/tests/test_worker_runner_preparation.py
- services/api/src/ge_api/services/run_group_lanes.py
- packages/ge-core/src/ge_core/gcp_batch/runner.py
- packages/ge-core/tests/test_source_token_phase.py
- packages/ge-core/src/ge_core/harbor/harness_releases.py
- packages/ge-core/tests/test_local_harbor_setup_egress.py
- packages/ge-core/tests/test_harness_setup_feedback.py
- services/api/tests/test_trial_directory_outputs.py
- services/api/tests/test_trial_directory_work_feedback.py
- services/api/tests/test_skill2env_runtime_lane_feedback.py
- services/api/tests/test_gcpbatch_gpu_admission.py
- services/api/tests/test_skill2env_local_runs.py
- packages/ge-core/src/ge_core/adapters/local_runner.py
- packages/ge-core/tests/test_local_runner.py
- services/api/src/ge_api/db/tables/jobs.py
- services/api/src/ge_api/routers/run_groups.py
- services/api/src/ge_api/services/sandbox.py
- services/api/tests/test_run_groups_api.py
- services/api/tests/test_sandbox_preflight.py
- web/src/app/(app)/tasks/[id]/workbench-run-setup.test.tsx
- web/src/modules/verifier-panel/module.test.tsx
- web/src/modules/verifier-panel/module.tsx
- web/src/app/(app)/tasks/[id]/workbench.tsx
- web/src/app/(app)/tasks/[id]/workbench-portfolio-feedback.test.tsx
- web/src/data/client.ts
- web/src/data/hooks.ts
- web/src/data/dataset-client.ts
- web/src/data/dataset-sharing-pagination-feedback.test.ts
- web/src/lib/job-status.ts
- services/api/src/ge_api/services/generated_task_receipts.py
- services/api/src/ge_api/services/run_admission.py
- services/api/src/ge_api/services/content_store_sweep.py
- services/api/migrations/versions/20261121_skill2env_retire_live_jobs.py
- services/api/migrations/versions/20261123_stamp_generated_origin.py
- packages/ge-core/tests/test_skill2env_removed.py
- services/api/tests/test_skill2env_routes_removed.py
- services/api/tests/test_skill2env_retire_migration.py
---


# Skill2Env private task conversion (removed)

Skill2Env, which turned a skill into a private Harbor task, was removed on 2026-11-21:
#2565 took out the web pages, and #2571 the API, the plugin package and the worker's
conversion lifecycle. Tasks it had already generated stay, kept private by the tables,
triggers and run-admission checks under [What stays](#what-stays). The whole note as it was
before the removal, with the conversion's contracts and dated evidence, is
`git show f50570413:okf/architectures/skill2env-authoring.md`; `f50570413` is the last
commit before the removal.

## What it was

A creator agent read a skill (a Markdown file or a folder, from a public GitHub repository,
a ZIP upload or NVIDIA's SkillHub index) and wrote a runnable Harbor task from it:
instructions, an agent/world Dockerfile, a separate grader Dockerfile, a verifier and a
reference solution. It ran in local Docker containers or on GCP Batch phase VMs, using the
owner's saved Codex login. The owner could then run the task, revalidate it with Oracle and
NOP trials, add it to a private benchmark or request sharing. GE adapted
[NVIDIA Research's Skill2Env](https://github.com/NVlabs/Skill2Env) and kept its license and
attribution.

## Removal (2026-11-21)

### Web pages

Since 2026-11-21 the web has no Skill2Env page: My Tasks lost its Skill2Env tile and
the generated task's workbench lost its portfolio, revalidation, sharing and run-history
panel. `web/src/data/skill2env-client.ts` is gone, the web no longer subscribes to the
owner's `skill2env:` topic, and the bridge no longer streams `/skill2env/sources/upload`.
Tasks Skill2Env already generated still list in My Tasks and open as ordinary private
tasks; their runs are deleted from a run table's row menu (`run-delete.tsx`), which
calls `/runs/delete/preview` and `/runs/delete` through `runs-client.ts`.

### API, plugin and live conversions

The same day the API lost every `/skill2env/*` route, `services/skill2env.py`, the API
plugin and `skill2env_schemas`. A former route now answers 404. The ge-core
`plugins/skill2env` package (engine, runners, the NVIDIA upstream code and its README)
is gone, and so are the `skill2env.*` settings and the `skill2env.enabled` deployment
switch; a deployment env file that still sets `GE_SKILL2ENV__*` is ignored. The two
`plugins/__init__.py` files (ge-core and API) stay as docstring-only modules.

Migration `0fe4b2a49b67` moves every `skill2env_generate` job that is `pending` or
`running` to `failed` with `failure_reason` `kind_retired`, not retryable. It clears the
job's `workflow_run_id`, so a worker on old code that still holds the conversion hits
`StaleRun` in `_owned_session` on its terminal write and cannot mark it completed. The
job's `skill2env_generations` row moves to stage `failed` with the same error. It prints
how many rows it changed. Before that it adds the check `ck_job_submissions_skill2env_retired`, which
refuses any `skill2env_generate` row that is `pending` or `running`. An API or worker still
on old code therefore cannot admit or claim a conversion after the migration: the write
fails in its own transaction and leaves nothing live. One such process is a local checkout
that has not pulled this change, sets `GE_SKILL2ENV__ENABLED` and points at the shared
database. The check is added
`NOT VALID` and validated in an autocommit block, as `c81a9e20f601` does. Its lock keeps
new rows out until the failing update commits. That block commits the check before
Alembic stamps the revision, so an upgrade that dies during `VALIDATE` leaves the check in
place. The rerun finds it in `pg_constraint`, skips the add and validates it, as
`20261117_draft_source_harbor_content.py` does. The downgrade drops only the check, and a
failed conversion stays failed. The migration cannot stop a conversion already running on
GCP Batch. That Batch job runs until it finishes, and nothing reads what it writes.

Revalidation was removed with the routes, so run admission's refusal of an edited generated
version (the receipt gate under [What stays](#what-stays)) is now permanent. Before the
removal, revalidation answered 409 unless a deployment set `skill2env.enabled` and configured
Skill2Env, and `deployment_switches.py` recorded that switch as off on every deployment.
Cancelling a conversion and withdrawing a sharing request were removed with the routes too.

### What stays

Until the tables are dropped, these stay:

- The tables `skill2env_sources`, `skill2env_generations`, `skill2env_task_origins` and
  `skill2env_share_requests` (`db/tables/skill2env.py`). An origin row holds a generated
  task's exact digest, its receipt (`evidence_digest`, `validated_at`) and its
  `security_approved_at`.
- The triggers on `tasks`, `task_shares`, `rfq_submissions` and `listings`
  (`trg_skill2env_task`, `trg_skill2env_shares`, `trg_skill2env_rfq`,
  `trg_skill2env_listing`). A fork or successor of a generated task gets its own origin row
  without its parent's approval. A generated task without approval cannot become public or
  accepted, and cannot be shared, listed or put in an RFQ.
- `tasks.generated_origin`: NULL for an ordinary version, `unapproved` or `approved` for a
  generated one. Migration `d1a7c3e59b24` (`20261123_stamp_generated_origin.py`) stamped it
  from the origin rows, the task trigger sets it, and the access, run-visibility and
  benchmark-sharing checks read it. No application code writes `security_approved_at`, so an
  unapproved task stays private.
- The receipt gate (`_require_generated_validation` in `services/sandbox.py`, on every lane).
  A launch that resolves a sandbox (a new job, run group or comparison, a Harbor check, a
  grading retry) checks it; an agent or run-group retry copies its source job's sandbox
  settings and is not checked again, and a draft revision skips the lookup and runs as its
  submitter's own bytes (`_trusted_runtime`). Such a launch of a committed generated version
  needs its origin row to hold the version's exact digest and
  either a validation receipt or creation evidence that names the same job, task digest and
  archive digest (`generated_task_receipts.py`); creation evidence admits runs without
  claiming validation. Anything else is refused with "generated task version has no valid
  Skill2Env receipt and cannot run; revalidation was removed". A task store outage while a
  launch reads the creation evidence answers 503 (`TaskStorageUnreachable`, mapped in
  `main.py`). `run_admission.py` reports readiness from the origin row alone and does not
  read the creation evidence, so a creation-only version reads runnable and its launch can
  still refuse it. `owner_trust.py` refuses owner trust to a generated version.
- The `skill2env:<owner>` live topic, which row triggers on `skill2env_generations` send and
  `LIVE_KINDS` in `live_changes.py` lists as `self`. No page subscribes to it.
- The content-store sweep's hold on every generation's receipts (`_skill2env_evidence_digests`),
  and the launch count `services/activity.py` still takes from `skill2env_generations` rows.
- A pending `skill2env_share_requests` row keeps the runs of its selected trials out of owner
  deletion (`owned_run_deletion.py`). The withdraw route is gone, so those rows stay pending.

The creation-plugin lookup seam was removed; these retained tables, topic, evidence
hold and receipt checks no longer depend on runner registration.

## Portfolio API

Every `/skill2env/*` route (config, SkillHub search, source snapshots, generations, task
history, revalidation and sharing requests) was removed with the API on 2026-11-21, and the
published API schema lists no `/skill2env` path (`test_skill2env_routes_removed.py`).
`POST /custom-benchmarks/{benchmark_id}/tasks/append` stays and appends exact owned task
versions to a private benchmark. Owner-selected run deletion is described in
[run-submission](run-submission.md).

## Hosted runner operations

Skill2Env hosted conversion was removed on 2026-11-21. Its former phase-image,
service-account, event-topic and resource settings no longer configure live
conversion jobs. Ordinary task-kind runner image verification remains on the
shared worker path. The shared image builder has no `skill2env` provider or Dockerfile
target (`test_the_retired_skill2env_runner_is_no_provider_or_target`).

Three remnants are still in the tree:

- `infra/gcpbatch/main.tf` still grants the runner service account object admin on the
  Batch bucket's `skill2env/generation/` and `skill2env/validation/` prefixes
  (`runner_batch_writes`), and `test_run_bucket_access.py` asserts both.
- `infra/db-dumps/install-backup-agent.sh` still mirrors the bucket's `skill2env/` prefix
  along with `jobs/` (the `GE_BACKUP_MIRRORS` default).
- The worker's Batch event reader still accepts the `ge-s2e-<32 hex>-<phase>` job-name shape
  (`batch_events.py`).
