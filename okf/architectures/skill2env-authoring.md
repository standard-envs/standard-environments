---
type: architecture
title: Skill2Env private task conversion
description: The Skill2Env conversion removed on 2026-11-21, and the generated-task records, receipts and guards that stay until its tables are dropped.
status: draft
tags:
- skill2env
- authoring
- harbor
- security
- portfolio
sources:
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
- services/api/src/ge_api/services/skill2env.py
- services/api/src/ge_api/routers/skill2env.py
- services/api/src/ge_api/skill2env_schemas.py
- services/api/src/ge_api/services/owned_run_deletion.py
- services/api/src/ge_api/routers/owned_run_deletion.py
- services/api/migrations/versions/20261001_skill2env.py
- packages/ge-core/tests/plugins/skill2env/test_contracts.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_boundaries.py
- packages/ge-core/tests/plugins/skill2env/test_generator_image_integrity.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_audit.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_lifecycle.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_second_wave.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_third_wave.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_fourth_wave.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_fifth_wave.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_sixth_wave.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_seventh_wave.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_eighth_wave.py
- packages/ge-core/tests/plugins/skill2env/test_creator_network_bootstrap.py
- packages/ge-core/tests/plugins/skill2env/test_creator_lifecycle_resources.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_receipt_write_feedback.py
- packages/ge-core/tests/plugins/skill2env/test_public_cli_setup.py
- packages/ge-core/tests/plugins/skill2env/test_inherited_base_policy.py
- packages/ge-core/src/ge_core/plugins/skill2env/__main__.py
- packages/ge-core/tests/plugins/skill2env/test_contract_digest_feedback.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_separate_grader.py
- packages/ge-core/tests/test_image_sources.py
- packages/ge-core/src/ge_core/harbor/image_sources.py
- packages/ge-core/tests/plugins/skill2env/test_upstream_source_boundary.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package.json
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator-package-lock.json
- packages/ge-core/tests/control_plane_allowlist.toml
- packages/ge-core/tests/plugins/skill2env/test_review_shape_20261005.py
- packages/ge-core/tests/plugins/skill2env/test_review_bundle_shape_20261005.py
- packages/ge-core/tests/plugins/skill2env/test_review_consumer_policy_20261005.py
- packages/ge-core/tests/plugins/skill2env/test_review_network_policy_20261005.py
- packages/ge-core/tests/plugins/skill2env/test_generator_policy.py
- packages/ge-core/src/ge_core/plugins/__init__.py
- packages/ge-core/src/ge_core/plugins/skill2env/__init__.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/LICENSE
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/THIRD_PARTY_NOTICES.md
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/UPSTREAM.md
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/__init__.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/__main__.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/axes.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/batch.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/buildaudit.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/bundle.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/cli.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator.Dockerfile
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/generator.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/models.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/output.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/pipeline.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/prompts.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/submit.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/task_config.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/tracker.py
- packages/ge-core/src/ge_core/plugins/skill2env/_upstream/validation.py
- packages/ge-core/src/ge_core/plugins/skill2env/contracts.py
- pyproject.toml
- packages/ge-core/tests/plugins/skill2env/test_intake_selection_lifecycle.py
- packages/ge-core/tests/plugins/skill2env/test_intake_snapshot_fidelity.py
- packages/ge-core/tests/plugins/skill2env/test_intake_fourth_wave.py
- packages/ge-core/src/ge_core/plugins/skill2env/sources.py
- packages/ge-core/tests/plugins/skill2env/test_sources.py
- packages/ge-core/tests/plugins/skill2env/test_intake_feedback.py
- packages/ge-core/tests/plugins/skill2env/test_intake_second_wave.py
- packages/ge-core/tests/plugins/skill2env/test_intake_third_wave.py
- packages/ge-core/src/ge_core/plugins/skill2env/engine.py
- packages/ge-core/tests/plugins/skill2env/test_buildaudit.py
- packages/ge-core/tests/plugins/skill2env/test_engine.py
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
- packages/ge-core/src/ge_core/plugins/skill2env/gcp_runner.py
- packages/ge-core/src/ge_core/plugins/skill2env/runtime.py
- packages/ge-core/tests/plugins/skill2env/test_generator_security.py
- packages/ge-core/tests/plugins/skill2env/test_runtime.py
- packages/ge-core/tests/plugins/skill2env/test_phase_runtime_feedback.py
- packages/ge-core/tests/plugins/skill2env/test_gcp_runtime_feedback.py
- packages/ge-core/tests/plugins/skill2env/test_phase_second_wave.py
- packages/ge-core/tests/test_build_batch_runner_image_script.py
- scripts/build_batch_runner_image.py
- packages/ge-core/src/ge_core/plugins/skill2env/README.md
- packages/ge-core/tests/plugins/skill2env/test_local_second_wave.py
- packages/ge-core/src/ge_core/adapters/factory.py
- packages/ge-core/src/ge_core/plugins/registry.py
- packages/ge-core/src/ge_core/plugins/skill2env/local_runner.py
- packages/ge-core/src/ge_core/plugins/skill2env/local_runtime.py
- packages/ge-core/src/ge_core/plugins/skill2env/plugin.py
- packages/ge-core/tests/plugins/skill2env/test_local_682_feedback.py
- packages/ge-core/tests/plugins/skill2env/test_settings_681_accounts.py
- packages/ge-core/tests/plugins/skill2env/test_settings_681_capacity.py
- packages/ge-core/tests/plugins/skill2env/test_settings_681_preflight.py
- packages/ge-core/tests/plugins/skill2env/test_settings_iam_681_remaining.py
- packages/ge-core/tests/plugins/skill2env/test_local_conversion.py
- packages/ge-core/tests/plugins/skill2env/test_local_runtime_feedback.py
- packages/ge-core/tests/plugins/skill2env/test_factory_runtime_feedback.py
- packages/ge-core/tests/plugins/test_creation_plugins.py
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
- services/api/tests/test_skill2env_intake_quota.py
- services/api/tests/test_skill2env_intake_durability.py
- services/api/tests/test_skill2env_sharing_quota.py
- packages/ge-core/tests/plugins/skill2env/test_intake_before_store.py
- services/api/tests/test_api_second_wave.py
- services/api/src/ge_api/services/run_group_retries.py
- services/api/openapi.json
- services/api/src/ge_api/main.py
- services/api/src/ge_api/services/jobs.py
- services/api/src/ge_api/services/trial_analysis.py
- services/api/tests/test_owned_run_deletion_feedback.py
- services/api/tests/test_skill2env_intake_feedback.py
- services/api/tests/test_skill2env_portfolio.py
- services/api/tests/test_skill2env_684_retention.py
- services/api/tests/test_skill2env_review.py
- services/api/tests/test_skill2env_plugin_lifecycle.py
- services/api/tests/test_skill2env_auth_release_feedback.py
- services/api/src/ge_api/plugins/__init__.py
- services/api/src/ge_api/plugins/registry.py
- services/api/src/ge_api/plugins/skill2env.py
- services/worker/src/ge_worker/service.py
- services/worker/src/ge_worker/settings.py
- services/worker/tests/test_skill2env_worker.py
- services/worker/tests/test_skill2env_worker_feedback.py
- services/worker/tests/test_plugin_second_wave.py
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
- infra/gcpbatch/skill2env-runtime.md
- packages/ge-core/src/ge_core/plugins/skill2env/README.md
---



# Skill2Env private task conversion

## What the tool does

Skill2Env conversion was removed on 2026-11-21 (see [Removal](#removal-2026-11-21)):
most sections below describe code that is gone and stay as the record of how
existing generated tasks were made. The tables, guards and run admission for those tasks
stay until the tables are dropped.

This is the single Skill2Env architecture and operations note. The
[package README](https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/README.md)
contains the app quickstart and real-project testing checklist. Technical contracts,
API behavior and dated evidence are kept here rather than in per-PR notes.

Skill2Env uses a creator agent to turn a skill into a runnable Harbor task. The
skill supplies the workflow and standards. The task supplies a concrete project
or other starting material, an assignment, and a grader. GE adapts
[NVIDIA Research's Skill2Env](https://github.com/NVlabs/Skill2Env) and retains its
license and attribution.

Local Docker conversions and real solver trials have been exercised; the
[dated local validation evidence](#local-validation-evidence)
records the projects, commits, scores and limitations. Hosted GCP conversion
still needs live acceptance. Passing unit tests does not establish that path.
An exact generated-task creation or validation receipt permits owner execution
on Docker and GCP Batch. When the task store cannot be reached as a launch reads the creation
receipt (`generated_task_receipts.runnable_generated_tasks`), the launch answers 503 with a retry message
instead of a 500 (`services/task_storage.py`). The task remains private and draft; execution does not approve
sharing. Edited versions require revalidation. A generated task's org is
`skill2env-` plus a hash of its owner, and its first mint claims that org for the
owner (`task-orgs.md`).

## Inputs and pinned projects

The GE form currently takes a skill, a saved Codex login, and generation options.
A skill can be one Markdown file or a folder with supporting files. A GitHub
skill is frozen at a commit. That commit identifies the **skill's source**, not
the project the solver will work on.

The optional **Use a project at a commit** section accepts a public GitHub
repository URL, full target SHA, optional full comparison SHA, and assignment.
These fields live in `GenerationOptions`, the generation's existing JSONB options,
and the frozen `GenerationInput` inside its ordinary job submission. No migration
or new runner image setting is required. Older option dictionaries normalize
through the current model before idempotency comparison, so existing retries
remain valid. A different project, SHA or assignment cannot reuse a request key.

For example, choose `https://github.com/theskumar/python-dotenv`, target
`2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6` and comparison
`751f8c148222e58aa173c83c4e5e6cfccb2cc124`, then assign a review of that actual
diff with file/line evidence and reproductions. The
[package walkthrough](https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/README.md#use-a-real-project)
gives the form inputs, generated Dockerfiles and first-trial steps.

Both Docker and GCP authoring call the same engine. Before native inference,
trusted Git acquisition fetches the exact objects through generation egress
into a 128 MiB/20,000-inode container tmpfs,
without mounting the model login or running repository setup. Planning and every
creator attempt receive independent copies of the snapshot and the same
assignment. The creator cannot replace the supplied checkout with invented
starting material. A source failure stops conversion before planning.

The candidate keeps the initial checkout under `environment/project`, including
Git objects, public tests and license files. Its world Dockerfile copies that
tree to `/workspace/project`; the separate grader owns private answers and checks.
Regular-file CAS transport uses `core.symlinks=false`: link blobs remain files,
and the world Dockerfile persists `core.symlinks=true` before restoring links
inside its container. The engine checks
source bytes, executable modes and original objects/refs before retention.
Git configuration, hooks and attributes are bound too; only `.git/index`,
`.git/logs/**`, `ORIG_HEAD` and `FETCH_HEAD` are mutable bookkeeping.

The creation receipt records the requested repository, both commits, assignment,
checkout representation and original snapshot's shared-CAS digest. Conversion
history shows the selected target; `project-input.json` accompanies the retained
task. Hash-named inputs stay in the shared CAS on hosted runs. Creation remains
private without solver or quality scores. For every creation the validation
phase builds the world through the ordinary source builder, then runs an
offline, credential-free probe through the image’s `/bin/sh` without host mounts.
The identity probe runs for tasks with or without a project. For supplied projects,
Git enumeration must succeed before link checks. Its Git checks require the
selected HEAD, unchanged tracked source/modes, an index matching the target and
reachable objects from both supplied commits within the acquired shallow history,
and an available comparison diff when supplied. Connectivity verifies object presence,
not blob integrity. Link-bearing targets must keep effective symlink support for later
solver checkouts; unset true defaults remain valid. Untracked installation outputs are
allowed. These checks use the authored image’s tools, which can forge their output.
Host snapshot binding includes Git configuration, hooks and attributes; an authored
Dockerfile can change those inside the image. These checks provide runtime
compatibility evidence, not hostile-image attestation or sharing approval; sharing still requires the separate security review.
Harbor's configured execution override is preserved. With no override, the host
uses the built image's safe user/group setting; unusual image names normalize to
numeric IDs only after confirming unchanged UID, GID and supplementary groups.
Framed probe and image-inspect values tolerate Docker and container warnings;
those diagnostics remain in the build journal. This covers inherited and ARG-selected
defaults without a Dockerfile parser. The grader
still builds at ordinary trial time. The receipt roots the build journal and
original snapshot for referenced-only sync and purge. Every generation keeps its
receipt and build journal, including intermediate revalidations after the current
receipt changes; non-project receipts use `world_identity` rather than `project_world`.
Collection excludes the live checkout and any recursive ancestor such as `/workspace`.

This initial project path supports public GitHub only. Acquired snapshots,
including Git objects and directories, must fit 64 MiB and 5,000 entries before
planning starts. The remaining half of the 128 MiB/10,000-entry task budget is
available for authored recipes, tests, solution and metadata. An admitted project
does not guarantee conversion: the completed task must still fit the total cap.
Both target and comparison revisions are checked for submodules, LFS pointers and
links incompatible with the grader archive. Absolute links and links escaping the
archive root fail; relative links within that root remain supported. Acquisition
copies the admitted target to host output only after checking its full tree budget.
A fetch or temporary checkout exceeding the tmpfs cap fails before planning.
Missing commits also fail visibly.
Existing requests without a project retain planner-selected starting material.
The standalone CLI disables local generation; use My Tasks with GE's configured
disposable VM runner. The app does not yet upload local project archives or
authenticate private GitHub repositories.

## How a conversion becomes a task

1. **Snapshot the skill.** GE retains the selected skill and its supporting files
   without running them during intake.
2. **Acquire the supplied project and plan.** If supplied, the execution host
   freezes the requested project commits first. The planner reads the skill, selects a workflow and
   recommends concrete starting material. One skill can produce up to eight
   task variants; set the task limit to one for a small exploratory conversion.
3. **Define the task.** The task contains instructions, starting project files,
   an agent/world Dockerfile, a separate grader Dockerfile, a verifier and a
   reference solution. The creator assists with these definitions; the owner
   can inspect and edit them. Neither task image is a platform runner image.
4. **Save the private draft.** GE checks the file layout and Harbor schema, pins
   image dependencies, builds the world and runs its offline, credential-free
   identity/project probe before retaining the exact bytes. Grader builds and
   Oracle/NOP trials remain deferred; creation does not claim runtime validation.
5. **Choose a trial.** The owner can run the task or add it to a private custom
   benchmark. The selected Docker or GCP runner builds both task images on
   demand. Explicit revalidation runs Oracle/NOP; a solver trial uses the
   chosen agent. Each result belongs to the retained task version.

A typical generated task has this layout:

```text
task/
  instruction.md
  task.toml
  environment/
    Dockerfile          # agent/world image
    project/            # bundled starting project
  tests/
    Dockerfile          # separate grader image
    test.sh
    ...                 # verifier and private reference data
  solution/
    solve.sh
```

The creator places the project in the environment build context and writes the
Dockerfile to copy it into the solver's workspace and install its dependencies.
The grader gets the retained solver outputs through Harbor's artifact contract;
private answers stay in the grader. For a supplied project, GE injects
`verifier.collect` after the solver to write `/workspace/output/project.tar` with a
top-level `project/` directory. The task declares `/workspace/output` as an artifact
instead of the live checkout. The grader must extract the archive inside its own container
with Python `tarfile` and `filter="data"`, never on the execution host.
Conversion creates these files once. Later
trials execute the retained task version rather than regenerate it. Private saving
permits shared starting files in the agent and grader contexts. The grading-copy
check remains part of requested validation; saving grants no grading approval.

Oracle/NOP prove setup and grading controls. They do not prove review quality,
real-agent success or a benefit from supplying the skill. Those claims require
real solver evidence against the unchanged task. The generated task uses the
normal Harbor environment and grader contract; the conversion host is the
machine that authors and validates that task.

## Enablement and background checks

The stack operator enables the tool with this line in the stack's `.env`, then
restarts the API and worker:

```dotenv
GE_SKILL2ENV__ENABLED=true
```

This is the feature switch. Backend images and runtime configuration belong to
[local setup](https://github.com/davidbzyk/general-environments/blob/f50570413aeb314614709d86d2435f0df024503a/packages/ge-core/src/ge_core/plugins/skill2env/README.md#local-conversion)
and the [hosted runtime](#hosted-runner-operations).

The worker checks creation-runner readiness only for a job waiting for admission
on that tool's selected backend. An idle tool makes no readiness probe. Active
conversion status checks collect progress and completion; closing the tile does
not cancel that work. See [worker lifecycle integration](#worker-lifecycle-integration).

## NVIDIA package and creator contracts

The implementation ships in `ge-core` as `ge_core.plugins.skill2env`; the
platform registration and lifecycle handlers are in `ge_api.plugins.skill2env`.
The worker dispatches registered creation kinds rather than loading external
plugin code. NVIDIA Research's Apache-2.0 source is pinned to
`3fe416cecfeb1ac1d62bd1b5e799f8f248c5ba91`. Copyright, SPDX headers, license and
third-party notices remain beside the vendored files. There is no bundled
SkillHub corpus or collection license archive. Imported assets keep their licenses.

The default authoring recipe pins the official Node 24.22.1 multiarch index (`.nvmrc`'s release),
Debian snapshots at `20261022T000000Z`, and Codex 0.146.0 with npm integrity
hashes and package scripts disabled. The execution host builds only that recipe
and its lockfiles through `TaskImageBuilder`, then uses the inspected image ID.
An operator-provided immutable image may select another CLI version; it remains
a trust input. Local image-ID binding does not attest signed publisher provenance.
A snapshot older than the base image cannot install over the base's own packages
(from 2026-10-23 to 2026-10-25 `apt-get` failed on `perl-base`), so the Dockerfile
records the base's digest with its build time, and `test_generator_image_integrity.py` fails when the
`FROM` digest moves without that note or a snapshot timestamp falls before the build time.

The creator receives workspace access, a protected native login mount and no
blanket shell approvals. A credential-free startup probe must demonstrate usable
workspace writes and denied direct, linked and procfs login reads before real
authentication is mounted. Containers drop capabilities and set no-new-privileges;
the Docker profile exceptions needed by the nested sandbox remain explicit.
Diagnostics use the shared credential scrubber. Native error events determine
retries; agent-authored messages do not grant them. Version and isolation probes
run offline. Source staging verifies admitted bytes and canonical executable modes.

Standalone generation through the CLI is refused before run state or Docker
work because a shared local builder has no per-job disk quota. The private pipeline
remains available to GE's execution runtime. Existing resume markers bind admitted
source bytes and accepted task digests; structural discovery cannot replace
acceptance. Linked, special or overlapping source/output/private-state paths are
refused. Publication verifies the copied digest and uses descriptor-bound atomic
replacement for manifests and completion markers. Cancellation fences launches
and prevents a newly copied task from being published.

## External skill intake

Intake reads external content without executing its instructions or scripts.
Sources are a public GitHub file/folder, ZIP upload, or one selected entry from
NVIDIA's GitHub-backed SkillHub index. The ten-minute index cache contains metadata;
only selected skill and license assets are downloaded. GitHub refs, including
slash-containing branches and tags, resolve to immutable commits through bounded
requests. Truncated inventories, size mismatches, unsupported selected submodules,
invalid URLs and Git blob identity mismatches fail before persistence.

A source may expose at most 32 skills. Compressed ZIP input is limited to 32 MiB;
expanded source snapshots are limited to 128 MiB and 10,000 file/directory entries.
While streaming, an upload holds one of its owner's two upload slots, shared with
bundle, analysis and skill-overlay uploads. A third concurrent upload is
refused with HTTP 429.
Copied snapshots count independently against the staging budget. Intake rejects
traversal, encryption, duplicate/colliding paths, links, special files and unsupported
compression. Paths allow 255 UTF-8 bytes per component, 512 overall and 32 components.
YAML metadata rejects aliases and bounds nodes and nesting to 64 levels; names and
descriptions must be text. Executable modes come from source metadata, not suffixes.
License remapping cannot overwrite or nest conflicting selected assets.

Source parsing, bounded downloads, copying and cleanup run off the API event loop.
Cancellation waits for pending I/O before removing spools. All selected snapshots
are validated before the first storage write. CAS has no batch transaction; a later
storage failure can leave unreferenced content, which intake does not delete because
it may be shared. Stable selected-root names supply missing metadata defaults.

Owner intake admission runs before GitHub downloads, CAS writes or ZIP streaming.
It reserves the parser maximum of 128 MiB and 32 records against 1 GiB and 256
retained source records per owner. Exact immutable source rows commit before CAS
writes and remain charged after cancellation, storage failure or request rollback.
Malformed historical sizes charge the full source bound. GitHub transport, rate
limit and upstream-server failures return retryable HTTP 503; malformed input
returns HTTP 422 and oversized streaming input returns HTTP 413.

## Candidate acceptance and grading

One skill may generate up to eight sampled workflows. The requested cap is passed
to planning, with one-task fallback when planning fails. Each candidate retains its
realized archetype/verifier and sampled presentation axes. Creator futures are
observed in completion order so an unexpected failure cancels remaining creators;
inventory order remains the variant order. Terminal workspaces and private CLI
state are cleaned. Planner and creator host logs contain only trusted error codes
or exception types, plus numeric HTTP status and fixed native classifications.
Exception bodies, source text and agent/tool transcripts are excluded; native error
messages are classified without echoing their freeform content.
Candidate inventories and portfolio records keep generic reason codes.
Observer failures produce bounded warnings without discarding
completed work; a storage failure marks the affected variant without erasing siblings.

Every candidate is limited to 128 MiB and 10,000 entries after authoritative
`task.toml` writing. Equal/nested candidate roots, links, special trees and oversized
inventories fail before audit. Each request shares one registry resolver, bounded
to 16 distinct image dependencies; same-reference callers share one lookup and
unrelated lookups can progress independently. Returned manifests must match pins.
Complete index/manifest hashes retain Docker platform selection and equal-digest
mirror approvals. Anonymous lookups use an empty Docker config rather than operator
credentials. Inspected platform configs cannot inherit ONBUILD instructions.

The parser inventories both world and grader dependencies and preserves Dockerfile
escape directives, continuations and heredocs while pinning FROM references.
External Dockerfile frontends, remote ADD, unaudited external COPY/RUN mount
references, task-level Compose overrides, nonempty grader ENTRYPOINT instructions,
network overrides and security entitlements are refused. Internal stage references,
local ADD, an empty ENTRYPOINT reset and nested project Compose fixtures remain
supported. Authored graders must stay alive for Harbor's later exec, rather than
run grading as the container entrypoint. Role builds follow the recorded GE build
policy; ordinary Harbor execution uses `SourceDockerEnvironment` and the secured
runner, with no implicit legacy auditor fallback.

Creation builds and probes the world, freezes structural evidence and imports a
private draft. It records `creation_checks_passed=true`, `runtime_validated=false`
and `quality_check_passed=false`, with no Oracle/NOP reward fields or validation
timestamp. A credential-free packaging phase owns those checks. Private creation
allows shared starting data in the world and grader; credential and private-source
provenance scans still apply. Creation alone proves neither grader execution nor
rubric quality.

Explicit revalidation checks the selected task ID, source ownership, content and
canonical archive digests, executable modes, admitted image approvals and build
hosts before calling Harbor. It restores the admitted config after the identity
probe and rechecks the archive after auditing. It does not repin or rewrite the
selected version. Both role runtime networks are disabled. Oracle must receive
exact full reward and NOP must meet its configured ceiling; GE's passing receipt
uses Oracle 1, NOP 0 and zero trial exceptions. Nonfinite/out-of-range dimensions,
terminal reward errors and malformed root or step error sidecars fail acceptance.
`quality_check_passed` stays false because this audit does not run Harbor analyze.

Privacy scans include binary/invalid-UTF-8 assets and bounded descriptor reads.
They refuse actual credentials, private source provenance and exact copied private
tests/reference files in environment assets, including renamed copies. Public
project tests under `tests/public/` may be shared; the exemption for identical role
recipes applies only to the exact two Dockerfile paths. Unchanged reference
scaffolding belongs in public tests, with changed reference files or a repair patch
kept private. Exact-byte checks do not prove resistance to transformed disclosure
or verifier-process tampering. Runtime acceptance never grants publication approval.

## Conversion phase isolation

The ordinary GE runner hosts generation and credential-free packaging on separate
disposable phase VMs. The task defines independent agent/world and grader recipes;
those are built on the execution host, rather than pre-published as platform images.
Their Maven, Gradle, sbt, corepack and Yarn 2+ steps reach the build proxy through the variables
`BuildNetwork.tool_proxy_variables` names, which every stage of the copy the builder builds defaults to a
private `GE_BUILD_PROXY_<NAME>` build argument; the same set turns npm's update check off, which hangs
npm 10 behind the proxy.
A grader recipe built `FROM` the agent/world image repeats that build and gets both build clocks
added together.
Both phases share a single launch attempt and its reservation when the GCP Batch
lane reserves capacity. A quota wait can release that reservation before execution
and take a fresh one when the attempt can launch. Only the trusted host adapter
receives the host Docker socket and VM identity. Generated workloads have
no Docker socket, cloud credentials or host namespace.

On root phase hosts, creators run as UID/GID 65532. Private mounts are handed
to that identity without following links or changing modes; non-root hosts keep
their original ownership. Startup failures retain bounded fake-login sandbox
diagnostics. A failed ownership handoff removes the temporary home and leaves
the cache empty so a later attempt prepares it again. Capability drops and
credential-read restrictions remain enforced.

The creator uses GE's packet-filtered public-host proxy; private IPv4/IPv6,
metadata and direct socket bypass are denied. Generation/build host lists use the
canonical exact-host parser before source I/O or credential/capacity writes; empty
lists mean deny all. Oracle/NOP and the separate grader remain offline. Approved
base pulls are distinct from Dockerfile RUN egress; dependency acquisition happens
under the declared build policy. Authored tasks cannot widen it with Docker flags.

Batch receives the job-owned Secret Manager version reference, not its login
payload. The trusted generation process fetches that version after startup, so
Batch agent command logging cannot expose the payload. Older launchers can still
supply the existing in-process environment input.

The generation identity receives access only through the job-owned credential
channel. Credential intent is durable before creation; recovery needs the saved
version to launch. Original and rotated hosted login payloads are bounded to
64 KiB. Only changed, valid same-account rotation is reconciled against the unchanged
owner vault under locks. The mounted login and private channel are removed before
packaging. A missing generation job requires a bound receipt or durable stop
evidence; disappearance alone cannot release the login. Release remains retryable
without rereading an already deleted secret.

Durable cancel intent, deterministic phase names, checkpointed handles and separate
completion/rotation receipts survive stale writes and worker restarts. Launch
rechecks cancellation, credential release, workflow ownership and selected image
proof after readiness, wheel staging and admission. A VM created across the final
cancellation race is cancelled through the existing adapter. Deadlines prevent a
new packaging launch. Recovery refuses a changed project/region launch namespace,
while existing jobs remain pollable at their saved names. Unknown/foreign labels
are reported for operator review. Completion objects are bounded to 4096 bytes;
validation results are bounded to 64 KiB before JSON/schema parsing.

## Local conversion lifecycle

The explicit Docker backend is confined to an enabled local development deployment
with local storage. It reuses the existing trusted sidecar named by
`GE_GCPBATCH__EGRESS_SIDECAR_IMAGE`, which must be staged locally as
`<repository>@sha256:<64 lowercase hex digits>`. It needs no cloud resources.
Creator and packaging run in separate processes with a durable job journal. The helper uses pin-specific
aliases and `linux/amd64`, including on ARM64 Docker; task and authoring images keep
normal Docker platform selection. A trusted process-local Harbor context supplies
the sidecar pin and is restored afterward. The default authoring recipe builds on
demand and its owned resources are cleaned after use.

Local generation checks encoded login size against its one-MiB cap before parsing
or private writes. Finalization holds the job lock through rotation persistence
and mounted-login removal, then releases it before Docker teardown. Failure,
timeout and cancellation preserve valid rotation for worker reconciliation.
A pending durable copy protects rotation if final publication fails; cleanup
retains the sole validated recovery copy if even that write fails. Teardown failure
records the intended outcome and keeps the handle nonterminal for retry.

An interrupted pre-spawn submission retires its intent under lock so the same job
can retry. Running/unknown processes fence cleanup and relaunch. Status rereads
the journal after an inactive-process probe so a just-written success survives.
Reaper startup failure uses an asynchronous fallback until the child is reaped.
Cancellation replaces a pending success under the admission lock. All cleanup is
job-scoped. Local development evidence creates no production dependency on a Mac.

## Private task records

Immutable source snapshots, generation progress, task origins and sharing requests
are stored in Postgres. Trusted receipts are bounded, content-address verified and
bound to the owner, source, task ID and exact task/archive digests before import.
Creation is idempotent and remains a private draft. Failed revalidation retains its
reason without renewing runtime authority. Generated forks and edited successors
keep lineage and require new approval; parent security approval is not copied.
Database listing/RFQ publication guards prevent an unapproved generated lineage
from becoming public.

Benchmark append pins the exact owned task version without a preliminary fork.
Sorted task locks precede the benchmark lock, matching private-save membership
updates; ownership and live benchmark state are checked under those locks even
when an administrator acts for the owner. Runtime eligibility, benchmark membership
and public security approval are independent. Downgrade locks conversion/previews
and refuses while retained source, generation, origin, sharing or owner-preview
records exist. Use main's canonical Alembic graph; this feature does not migrate
Cloud SQL to another database.

## Portfolio API

The app form uses the authenticated API lifecycle. Paths below are relative to
the application's configured API prefix; current OpenAPI defines their envelopes.

| Method and path | Behavior |
| --- | --- |
| `GET /skill2env/config` | Server enablement, model/effort defaults and upload limit. |
| `GET /skill2env/skillhub` | Search paginated GitHub index metadata. |
| `POST /skill2env/sources/github` | Snapshot a public GitHub skill. |
| `POST /skill2env/sources/upload` | Stream a bounded ZIP snapshot. |
| `POST /skill2env/sources/skillhub` | Snapshot the selected catalog entry. |
| `POST /skill2env/generations` | Queue an owner/credential-scoped creation. |
| `GET /skill2env/generations` | Read owner-scoped conversion pages. |
| `GET /skill2env/generations/{generation_id}` | Read job status, stage, source, options, candidates and errors. |
| `POST /skill2env/generations/{generation_id}/cancel` | Record cancellation through the existing job system. |
| `GET /skill2env/tasks/{task_id}/history` | Read owned lineage and exact-version evidence. |
| `POST /skill2env/tasks/{task_id}/revalidate` | Queue credential-free validation of the selected version. |
| `GET`/`POST /skill2env/tasks/{task_id}/sharing-requests` | Read or record explicit sharing intent. |
| `POST /skill2env/sharing-requests/{request_id}/withdraw` | Withdraw intent without deleting its audit record. |
| `POST /custom-benchmarks/{benchmark_id}/tasks/append` | Append exact owned task versions. |

Generation requests include `source_id`, `credential_id`, `idempotency_key` and
`GenerationOptions`. Options include model, effort, task cap, optional project
`repository_url`/`commit`/`comparison_commit`, and assignment. Project/assignment
persist in existing JSONB and the frozen job request. Legacy option dictionaries
normalize before idempotency comparison; changing a project, commit or assignment
conflicts with the original key. A project requires a nonblank assignment, capped
at 8,000 characters. Unknown fields are refused.

An owner lock and active-conversion check run before native credential preflight,
so refused overlap cannot rotate a running creator's login. Requested reasoning
must exist in the selected model's saved catalog. Foreign/missing sources and
conversions are not exposed. Exact creation or runtime receipts admit first
private source-built trials on Docker/GCP through ordinary owner submission;
receipt eligibility is checked once per task/digest and batched for groups.
Other tasks retain ordinary admission. Hostile-image attestation and publication
approval are not implied.

## Security and sharing

Sharing is an owner request for an exact task version, with an explicit optional
selection of completed trial IDs. Empty selection shares no trial history.
Requests stay pending/private until separate approval. Creation uses a fail-fast
owner transaction lock, allows at most 1,000 selected trial IDs, and retains at
most 256 request records per owner, including withdrawn requests. Sharing history
is paginated with default 50, maximum 100. Unsupported overlap/quota returns 429.

Owned deletion keeps its `DeletionConfirmation` OpenAPI component and preview-token
payload; draft deletion likewise keeps `DraftDeletionConfirm`.
Owned deletion uses a server-issued hashed preview token and confirmation, with
up to 200 runs per preview and at most five previews per owner within the shared
limit. Confirmation locks source jobs and task identities, rechecks eligibility
and refuses active recovery, dependent retry/regrade/analysis evidence (a regrade
selected in the same deletion is purged before its source) and completed graded
canonical public runs. A preview adds every other judge's grading of a selected run
(`grading_purpose = "additional"`), whoever added it, so those are purged with it. It has no owner age cutoff; admin bulk deletion keeps
its own minimum age. A failed cleanup keeps the retained roots. Successful deletion
removes selected transcripts/artifact roots but keeps audit tombstones, task roots,
adjacent evidence and shared files. Purged jobs cannot resolve imported output,
cached transcripts, analysis or retry authority; admin views withhold Harbor results
while retaining identity/spend. Existing GC traces stored/protected references and
reclaims only unreferenced objects, preserving unknown and shared content.

Generated native-login isolation follows GE's current run boundary. The current
single-owner exploratory deployment retains shared trusted-host identities; that
does not establish phase-scoped IAM or multi-user separation. Future hosted
multi-user authority and independent publication review remain separate work.
Mock receipt/security tests and local fake-login controls do not attest every
sandbox bypass or a live hosted security boundary.

## Worker lifecycle integration

Registered prepare, progress/checkpoint, completion and credential reconciliation
handlers dispatch by creation kind. Missing handlers fail closed; ordinary Harbor
jobs retain their existing path. Readiness probes cannot launch jobs. Only waiting,
admission-eligible jobs on this deployment's selected backend trigger readiness;
an idle disabled/unavailable tool causes no periodic readiness warning. A ready
creation kind contributes its resolved environment to capacity routing, while the
shared VM ceiling and lane allowlist still apply.

Generation/packaging use separate selected-policy keys under
`gcpbatch/skill2env/`. Normal runner preparation publishes the policy and signed
immutable image proof. Launch checks the selected SQL proof immediately before
Batch creation. Disabled conversions publish no phase policies. Phase transitions
checkpoint before preparation; recovery prepares packaging without rerunning
creation. Both phases ship wheels through `GcpBatchClients.tree_cas` with
`CODE_STORE_ENV=gs://{settings.storage.bucket}`. Task trees use that shared CAS too.
Named control records remain under the Batch bucket's `skill2env/control/<job>/`.
Generation and packaging write progress, archives and receipts under
`skill2env/generation/<job>/` and `skill2env/validation/<job>/`. Terraform grants
the shared runner object administration only on those two conversion output
prefixes in addition to ordinary `jobs/`; control records remain read-only to
that identity. No new hash-named object belongs in the Batch `sha256/` prefix.

Workflow ownership fences progress and credential writes. Status calls commit
before external I/O and re-lock before checkpointing; callbacks borrow their owned
session rather than requesting the same row from another connection. Rotation is
durable before channel release, including a final terminal status poll. Pending
native-auth jobs refresh their saved sign-in at launch; active jobs use runner
rotation. Another worker job does not refresh the sign-in while the native-auth job
is running; the creator's own claim does not prevent its initial refresh. Idle sign-ins
are not refreshed on a timer. Transient reconciliation or bounded persistence retry does not allocate
another paid creator attempt. Failed outcomes use common failure classification
and resource reconciliation retains each kind's known jobs across deployments.

## Normal Harbor runs and output collection

A retained task runs as an ordinary source-built Harbor task. The platform runner
hosts execution; the task's world and grader Dockerfiles define the two independent
workloads. Harbor transfers declared artifacts to their original paths in the
grader, constrained by host validation to `/workspace` so they cannot replace
private grader code or image executables. Agent native-login ownership follows the
observed image user or explicit override; runtime compatibility is probed before
retention. The conversion skill is not automatically installed into the solver;
job-provided skills/overlays are an explicit run choice.

Every task derives setup/run egress from the existing provider-support registry
and admitted model route (prebuilt images included since 2026-10-28). Setup
allows declared package/release hosts; it does not open provider inference endpoints.
Execution permits that run's gateway, BYO base URL or supported provider endpoint plus
admitted sign-in hosts. A source build refuses an unreviewed service harness or one without
provider support. A prebuilt task keeps its existing admission and runs such an agent with no
hosts added. The offline verifier and task/runtime policy remain enforced.

Declared output directories are indexed once, in manifest order, with overlap
and file deduplication. Unmatched artifacts cannot consume the output-member quota.
Safe-stat, size, traversal/depth, scrubbing and link checks still apply to direct
files and directory members; archive validation remains separate. Only the root
`artifacts/manifest.json` metadata is excluded from the member quota. A retained
reward is shown as Scored even without criterion details; grading method and
validity-gate status remain separate. Reward dimensions, readable output and
trajectory should be inspected rather than interpreting one aggregate as proof.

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
switch; a deployment env file that still sets `GE_SKILL2ENV__*` is ignored.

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

Run admission still refuses an edited generated version until it is revalidated, on every
lane (`_require_generated_validation` in `services/sandbox.py`, reading
`services/generated_task_receipts.py`). Revalidation was removed with the routes, so that
refusal is now permanent. Before the removal, revalidation answered 409 unless a deployment
set `skill2env.enabled` and configured Skill2Env, and `deployment_switches.py` recorded that
switch as off on every deployment. Cancelling a conversion and withdrawing a sharing request
were removed with the routes too.

### What stays

Until the tables are dropped, these stay:

- the `skill2env_*` tables and their triggers, which keep generated tasks and their
  successors private and out of listings and RFQs until security approval;
- the `skill2env:` live topic those triggers send, which no page reads;
- the content-store sweep's hold on generation evidence;
- the receipt checks in `generated_task_receipts.py`.

The creation-plugin lookup seam was removed; these retained tables, topic, evidence
hold and receipt checks no longer depend on runner registration.

## Hosted runner operations

API startup configures publication verification for task-kind runners before
capability probes, using the same trusted authority as request-time checks.

For an already configured GCP/GCS deployment, enable conversion with
`GE_SKILL2ENV__ENABLED=true` and restart its API/worker normally. Generation and
packaging default to the ordinary `GE_GCPBATCH__RUNNER_IMAGE` and configured account.
No separate creator-image deployment, phase accounts or Terraform resources are
required. Optional existing phase image/account overrides retain converter
entrypoint/publication checks; email syntax checks do not verify IAM. Isolation
policy version 1 is the default. Readiness still needs the configured private
Batch network/subnetwork, immutable sidecar, registry login, shared CAS, signed
image preparation and worker-bound admission. Direct unbound runner factories
cannot launch hosted conversions.
When no worker image admission is bound, readiness reads each phase image's
entrypoint and toolchain labels with one `metadata_for` call, which resolves a
tag to one digest and reads that digest's config once, so a moved tag cannot pair
one build's entrypoint with another build's labels (2026-11-21). Inspection
(`inspect_runner_image`) makes the same single read. The resolver keeps no cache,
so during a registry outage readiness now fails on a sidecar configured as a tag
(a digest-pinned sidecar already failed) and on each phase image's config read.

`GE_SKILL2ENV__GENERATOR_IMAGE` and `GE_SKILL2ENV__VALIDATION_IMAGE` may select
existing pinned phase images; those images must start
`ge_core.plugins.skill2env.runtime`. The worker supplies the ordinary runner's
converter bootstrap when no override is set.

`GE_SKILL2ENV__CODEX_IMAGE` optionally selects an immutable child authoring image;
when unset, the execution host builds the bundled Dockerfile and lockfile. Images
resolved by the production registry client must use Artifact Registry. Tests with
an injected public-capable resolver do not establish production public-registry
support. The sidecar and any Artifact Registry Codex override must match
`GE_GCPBATCH__REGISTRY_HOST`, which the phase host uses for Docker authentication.

Each phase VM's Batch job names `GE_GCPBATCH__EVENTS_TOPIC` when it is set, like the lane's own
jobs, and the worker's event consumer maps `ge-s2e-<hex>-<phase>` to the conversion's row. The
reconcile also looks at each running conversion once per pass, since the batch status sweep
reads only `GcpBatchRunner` handles and a conversion's progress refreshes from that look.

`GE_SKILL2ENV__GENERATION_SERVICE_ACCOUNT` and
`GE_SKILL2ENV__VALIDATION_SERVICE_ACCOUNT` may select existing phase accounts.
Both default to `GE_GCPBATCH__RUNNER_SERVICE_ACCOUNT` when unset.

`GE_SKILL2ENV__GENERATION_ALLOWED_HOSTS` defaults to `chatgpt.com`,
`auth.openai.com`, `api.openai.com`, `github.com`, `raw.githubusercontent.com`,
`pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org`, `docs.python.org` and
`developer.nvidia.com`. `GE_SKILL2ENV__BUILD_ALLOWED_HOSTS` combines GE's Docker
Hub transport hosts with Debian/Ubuntu package hosts, PyPI, npm and
`snapshot.debian.org`. Settings accept JSON host arrays; `[]` keeps that phase
offline. Additional public documentation hosts need an operator-reviewed entry.

Defaults are four parallel creators, eight VM CPUs, 16 GiB RAM and a 24-hour
deadline. Each creator receives proportional CPU/RAM and a 512-process cap.
The shared memory calculation reserves 2 GiB for host/Docker plus two 256 MiB
helpers and requires at least 6 MiB per creator. The fixed validator workload
uses two CPUs and 4096 MiB and must fit with the host reserve. Declared limits
cannot exceed the selected custom VM shape; locally unverifiable predefined and
shared-core shapes are refused, while custom `-ext` shapes are supported.

The phase archive includes bounded task trees, admitted source and a 64 KiB
inventory; `MAX_HANDOFF_FILES`, `MAX_HANDOFF_BYTES` and the compressed bound in
`runtime.py` define aggregate limits including tar/gzip overhead. Extraction
rejects escaping paths, links, special files and excess entries/expanded bytes.
Known inactive live jobs are cancelled through normal reconciliation. Provider
terminal evidence uses final event time, or creation time when absent. Existing
managed resources with unknown ownership are preserved for operator review.

Before declaring hosted acceptance, confirm a fresh conversion, world packaging,
private Postgres/CAS retention, normal solver execution, exact-version benchmark
membership and owned terminal cleanup. Verify actual shared-CAS reads from the
phase VM and compare the Batch `sha256/` inventory before/after. Do not provision
permissions or delete that prefix as a test. Exercise cancellation/recovery and
credential reconciliation separately where not covered by the happy-path run.

Hosted acceptance also requires both phases alongside concurrent ordinary Batch jobs;
generation and validation cancellation; uncertain-create recovery; worker restart;
partial failure; and private edited-version revalidation. From the actual workload
containers, probe private IPv4/IPv6 addresses, metadata, direct/proxy bypass,
malicious archive links and source-build network denial. Verify login rotation
updates only the unchanged owner credential, and result bundles, progress records,
logs and Temporal payloads contain no login material. Confirm owned terminal and
orphan cleanup. For phase-account overrides, verify actual IAM restrictions
separately; shared runner accounts do not establish phase-scoped permissions.
These are required acceptance checks, not claims that they have passed.

## Local validation evidence

The results below are dated observations, not an attestation of the current hosted
stack. Unit tests, manually authored controls, automatic creation, manual repair,
solver execution and public security approval are different claims.

| Evidence | Result and limitation |
| --- | --- |
| 2026-10-04 standalone invoice repair | Codex 0.146.0 / `gpt-5.6-sol` high generated one task; Oracle 1, NOP 0 and a real solver 1 on all five dimensions. Digest `569d90693be31b0afdb789e378bc6704ba841d43ab08d7051b60ad8279f810c7`. Local pipeline evidence, not hosted GE acceptance. |
| Separate grader and offline-build controls | Hand-authored tasks proved role separation and offline RUN enforcement, including a negative build-egress control. They did not run fresh creator inference. |
| 2026-10-04 app review flow | First candidate rejected; second passed controls, and the solver retained 0.9 traceability. Browser ZIP access was blocked; ZIP API intake was tested separately. No hosted or security approval claim. |
| Archived python-dotenv PR 662 | A local real Codex trial scored 1 on five verifier dimensions; GE validity gate was unfinished. This does not validate the later supplied-project path. |
| 2026-10-06 portfolio browser check | Selected exact version for an owned benchmark, inspected a retained run, requested then withdrew sharing, and kept runs at deletion confirmation. Local fixture-schema adjustment was required; no new conversion, solver or production migration ran. |
| 2026-10-07 default authoring | Job `0a0a06ac-8422-406a-b444-ca78c1e831da` retained task `dd7fdc902c8672f3b28fb8b055642909192f0bfb5f436bc0dd14914b9efb6489`. Import/benchmark checks passed on local CAS and isolated Postgres. An authored four-test build guard met only three tests, so the original trial failed before solving. |
| Manual repair of default task | Trial `ed20bcb1-ad2e-4195-aec2-d21848df0625` built both roles, ran Codex and graded six mixed rewards, including coverage zero. The original failed task remained intact; repair is not automatic conversion or full-score proof. |
| 2026-10-07 supplied project | Sentry code-review + python-dotenv target `2592a17ebc2ac1381aa30c48d7ff2005cc8be5f6`, comparison `751f8c148222e58aa173c83c4e5e6cfccb2cc124`. Creation `023c0de9-b61e-402e-bc85-a88dd556191b` retained digest `b8a9d5fe4aafe50116634999f697b5cb7fc889ee11acea9ff3c1df9363d5a8cc` without repair. |
| Supplied-project solver | Job `391cc0b8-d9b6-452c-83cc-55a86d19bf2e`: schema/traceability 1, controls 0.666667, reproduction/preservation 0. Two rubric defects involved Git ownership and unstated reader/control semantics. A separately labelled manual grader replay scored five ones on unchanged output; it was not another solver or an automatic all-pass conversion. |
| Supplied-world probes | Original checkout, Git objects and execution identities were tested through the normal builder, including UID/group fallback and refusal of omitted/changed source. Fake login ownership probes used no real credential. These test world packaging, not rubric quality or hosted compatibility. |
| 2026-10-08 hosted attempt | Generation `a9f81e23-125d-4e16-bde0-1a4c733e101c`, job `0dd3af4c-7186-4ccb-9a1f-d27097b338a8` reached the normal Batch generation VM, then failed the native sandbox probe before planning. No task, packaging phase or solver was retained. Exact VM/secret cleanup and no new Batch `sha256/` names were confirmed. |
| Root-host startup follow-up | Unmerged `fix/skill2env-hosted-sandbox-probe` uses UID/GID 65532 on root hosts and prepares private mount ownership. Actual bundled-image fake-login controls failed under UID 0 and passed under 65532 on arm64. No model/auth/cloud job ran. The earlier 1,193-pass receipt omitted its security-test image prerequisite. An independent rerun passed 1,192 cases and failed one because the default image was absent; 12 focused cases passed using the existing `ge-skill2env-fake-probe:20261008` image override. That diagnostic image is separate from bundled-recipe proof. Hosted amd64 conversion and solver remain pending. |

Private receipts are under `~/.cache/ce-review-skill2env/` and
`~/.cache/skill2env/project-input-20261007/`, including the hosted-readiness
failure, root-user controls and dated test logs. They contain the exact commands,
artifacts and manual interventions. Earlier per-PR review counts and migration
restack chronology remain in Git history; they are not current runtime instructions.
Preserve original failed tasks/results when recording later repairs or retries.

A public release still requires the independent approval process. No local result,
creation receipt, Oracle/NOP control or solver score establishes that approval.

## Compute usage metering (2026-10-18)

skill2env's Batch runner reports each phase VM it creates to the compute usage meter. Generation's attempt ends at its own VM's Batch event times when validation starts; validation, the last phase, has no phase report, so it closes from launch to terminal and says so (`compute-usage-metering.md`).

Each phase VM also carries the label `ge-user` (#1796), set to the frozen request's `owner_id` when that id matches `[a-z0-9_-]{1,63}` (a sign-in UUID always does; any other id, even one Google's label rule would accept, gets no label; `compute-usage-metering.md`). The runner reads it from `control/request.json` at launch, because `ConversionHandle` forbids unknown fields and so cannot hold it (`test_each_phase_vm_is_launched_for_the_owner`).
