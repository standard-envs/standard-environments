---
type: runbook
title: "Evaluation Jobs on Temporal Workflows"
description: "Operating the worker that runs every evaluation job as a Temporal workflow: queues, admission, recovery, cutover and rollback."
resource: "services/worker/src/ge_worker/main.py"
tags:
  - runbook
  - worker-queue
  - job-submission
  - trial-execution
  - temporal
timestamp: "2026-12-22"
status: stable
sources:
  - resource: "services/api/migrations/versions/20261127_score_cost_authority.py"
  - "okf/architectures/run-submission.md"
  - resource: "packages/ge-core/src/ge_core/harbor/baked_cli.py"
  - resource: "packages/ge-core/src/ge_core/live_relay.py"
  - resource: "packages/ge-core/src/ge_core/runner_build_events.py"
  - resource: "services/worker/src/ge_worker/runner_build_events.py"
  - resource: "services/worker/src/ge_worker/launch_needs.py"
  - resource: "services/worker/tests/test_hosted_team_launch_need.py"
  - resource: "services/worker/tests/test_job_workflow_continue_decisions.py"
  - resource: "services/orchestrator/src/ge_orchestrator/runner_build_events.py"
  - resource: "services/orchestrator/src/ge_orchestrator/runner_build_executor.py"
  - resource: "services/orchestrator/src/ge_orchestrator/runner_cloud_build.py"
  - resource: "services/orchestrator/src/ge_orchestrator/runner_main.py"
  - resource: "infra/gcpbatch/runner_build_events.tf"
verified:
  - by: "codex/harbor-analyze-cancellation"
    at: "2026-10-12T15:57:10.439231+00:00"
    status: pass
    method: "Read the cancellation handoff against _ack_terminal and direct cancellation callers; four previously failing analysis cases now pass, along with 35 draft-gate and 22 cancellation durability cases."
  - by: "codex/harbor-analyze-history"
    at: "2026-10-12T13:49:51.873267+00:00"
    status: unknown
    method: "Dependency-only: searched analysis, trial_analyze, wrapper and local-lane passages. Harbor analysis keeps the existing job workflow and extends terminal recording to cancellation; the remainder was not re-read."
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T13:20:00Z"
    details: "Dependency-only (GE analyze, 2026-10-12): run-submission.md, which this note depends on, gained only a frontmatter attestation."
    method: "Dependency-only: diffed run-submission.md against origin/main (one verified entry, body unchanged). This note was not read."
    status: unknown
  - by: "claude/import-archives"
    at: "2026-10-12T13:37:34Z"
    details: "Import archives (2026-10-12): named only because run-submission.md changed; that change adds one sentence on repository imports and nested archives."
    method: "Dependency-only: searched the body for archive, nested, credential check, check_upload_secrets and repo.tar; the archive hits are about deployment files, image archives or phase archives, not the upload credential check. The note was not otherwise re-read."
    status: unknown
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:14:55Z"
    details: "Attestation only (create with tasks, 2026-10-12): okf/architectures/run-submission.md gained an attestation stamp and no body change; nothing this note takes from it changed."
    method: "Compared run-submission.md with main: only its frontmatter stamp and timestamp differ. Not re-read otherwise."
    status: pass
  - by: "claude/upload-targets-lock"
    at: "2026-10-12T11:52:40Z"
    details: "Attestation only (target reads, 2026-10-12): run-submission.md, which this note depends on, gained a sentence on how a target read releases its session row before signing and takes a target-read slot; the worker loop reads no upload session."
    method: "Searched the note for upload_slot, UploadSlot, target_slot, target read, upload session and /targets; the hits are signed v2 receipts and signing authorities, which are unrelated. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T17:58:09Z"
    details: "Attestation only (upload sessions, 2026-10-11): run-submission.md gained the upload-session passage (ge push lists files, sends the missing ones to storage, finalize checks and indexes); nothing this note describes changed."
    method: "Searched this note for upload, bundle and finalize; its passages describe job dispatch and the worker, which upload sessions do not touch."
    status: pass
  - by: "claude/plugin-run-settings"
    at: "2026-10-12T10:50:00Z"
    details: "Plugin-run settings from Terraform (2026-10-12): the plugin-run paragraph adds that on the main VM both settings come from Terraform through deploy.env."
    method: "Read the added clause against compose.yaml's worker environment and ge-release.sh's deploy.env lines. The rest of the note was not re-read."
    status: pass
  - by: "claude/rerun-cleanup"
    at: "2026-10-11T23:41:15Z"
    details: "Rerun cleanup (2026-10-11): attestation only. run-submission.md, which this note depends on, gained one clause on the web's rerun key; searched this note for rerun, Run again and idempotency key handling of a rerun, and nothing it describes changed."
    method: "Searched the note; not otherwise re-read."
    status: pass
  - by: "claude/repo-import-owner-trust"
    at: "2026-10-11T22:00:00Z"
    details: "Attestation only (trust removal, 2026-10-11): run-submission.md, which this note depends on, now says author-scoped versions and drafts build on demand without a trust receipt; searched this body for trust, run_readiness and source builds, and nothing it describes changed."
    method: "run-submission.md, which this note depends on, now says author-scoped versions and drafts build on demand without a trust receipt; searched this body for trust, run_readiness and source builds, and nothing it describes changed."
    status: pass
  - by: "claude/alembic-head"
    at: "2026-10-12T10:20:00Z"
    details: "Attestation only (ALEMBIC_HEAD, 2026-10-12): run-submission.md gained only a frontmatter attestation for the schema_revision.py bump; its body, which this note relies on, is unchanged."
    method: "Diffed run-submission.md against origin/main: the only change is one verified entry; nothing this note cites from it moved. Not re-read otherwise."
    status: pass
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:34:30Z"
    details: "Attestation only (task storage unreachable, 2026-10-12): sandbox.py adds TaskStorageUnreachable at admission; the worker's held-job remap through admission_view is unchanged."
    method: "Read the held-job remap sentence (admission_view); the worker does not call _admission or _enter_view."
  - by: "claude/runs-across-versions"
    at: "2026-10-12T03:55:07Z"
    details: "Attestation only: run-submission.md, which this note depends on, gained a paragraph on reading a task's graded runs across its versions; the worker loop is unchanged."
    method: "Searched this note for runs.py, list_runs, GET /runs and versions; it describes the worker, not run listing reads."
  - by: "claude/task-delete"
    at: "2026-10-12T03:59:31Z"
    details: "Attestation only: run-submission.md, which this note depends on, gained a section on deleting a task version with its runs; no worker, queue or claim behavior changes. Searched this body for delete: its matches are worker cleanup paths this change does not touch."
  - by: "claude/batch-gpus-per-task"
    at: "2026-10-12T03:53:57Z"
    details: "Attestation only (gpus per task, 2026-10-12): run_group_lanes.py adds gpus to the gcpbatch lane row's per_task_kwargs, so launches now produce the GPU-and-CPU groups this note's placement paragraph already describes."
    method: "Read the group sizing paragraph (mixed GPU and CPU siblings) against the change; it needs no edit. The rest of the note was not re-read."
    status: pass
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:52:27Z"
    details: "Attestation only: run-submission.md, which this note depends on, gained one sentence on job_submissions.sandbox_graded_in_place (gcpbatch grades a task Harbor cannot regrade in place). Nothing this note describes changes."
    method: "Attestation only: searched the body for [[steps]], multi-step, shared mode, environment_mode, sandbox columns, environment_kwargs and grader phase; its grader-phase passages (placement, the 182 capacity regrade) describe two-phase jobs, which keep that path; a job graded in place fails at the agent stage and never takes it. Not re-read otherwise."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T20:02:21Z"
    details: "Run again (2026-10-11): attestation only. Searched this note for rerun and launch_request; the worker loop reads no stored launch, and a rerun's jobs are ordinary submitted jobs."
    method: "Searched the note; not otherwise re-read."
    status: pass
  - by: "claude/repo-import-owner-trust"
    at: "2026-10-11T22:00:00Z"
    details: "Attestation only (trust removal, 2026-10-11): run-submission.md, which this note depends on, now says author-scoped versions and drafts build on demand without a trust receipt; searched this body for trust, run_readiness and source builds, and nothing it describes changed."
    method: "run-submission.md, which this note depends on, now says author-scoped versions and drafts build on demand without a trust receipt; searched this body for trust, run_readiness and source builds, and nothing it describes changed."
  - by: "claude/in-app-plugins"
    at: "2026-10-12T03:00:00Z"
    details: "In-app plugins (2026-10-11): the 'Plugin runs' section is rewritten for the redesign: no job kind or lane, PluginRunWorkflow on the control worker, the Cloud Run job and the two settings it needs."
    method: "Read the section against ge_worker.plugin_runs (dispatch_start_plugin_runs, _ready's refusal), workflows/plugin_run.py and WorkerSettings.plugin_run_*; the rest of the body was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T02:00:00Z"
    details: "Attestation only (server credential check, 2026-10-10): run-submission.md, which this note depends on, gained sentences on the API's credential check for bundle and skill-overlay uploads; nothing this note describes changed. Earlier: Attestation only (run readiness): no note text changes; run-submission.md gained one paragraph on run_readiness on task reads. Earlier: Attestation only (result key, 2026-10-11): run-submission.md's launch-hold section gained the launcher's resultKey, a web-only change. Earlier: Attestation only (ge-analyze, 2026-10-10): run-submission.md gained an attestation for the analyses rename; nothing this note describes changed. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): run-submission.md, which this note depends on, now says an unchanged-judge regrade keeps only its judge's route and that bounded_tree_digest admits in-tree symlinks; nothing this note describes changed. Earlier: Attestation only (allowlist registry fetches): no note text changes. Earlier: Repo imports (2026-10-10): main.py registers RepoImportWorkflow and its three activities on the control queue's worker; the paragraph on what the control queue serves now says so. Earlier: Attestation only (local gate judge effort): no note text changes; run-submission.md gained a sentence on --judge-effort. Earlier: Attestation only (repo sources, 2026-10-10): run-submission.md, which this note depends on, gained only an attestation stamp; nothing this note describes changed. Earlier: Attestation only (per-user upload slots, 2026-10-09): no note text changes; run-submission.md gained one sentence on the skill-overlay upload holding an upload slot. Earlier: Skill overlays (2026-10-08): the Bundle cache paragraph now says a live job's skill overlay is protected from eviction and that prepare_task_job materialises overlays beside the bundles. Earlier: On-demand agent hosts (2026-10-08): the source-build section gains a paragraph on derived agent hosts for every offered harness. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; run-submission's leaderboard paragraph now says a round is keyed by its model and may be completed under another judge. Earlier: Completed round ids (2026-10-08): the startup paragraph's Schedule list adds the five-minute round-registry. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: Gateway pick past the page (2026-10-07): Attestation only: no note text changes; run-submission.md gained one paragraph in its launch-gate section about a gateway pick past the roster's embedded page. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph. Earlier: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (local image platform review fixes, 2026-10-06): no note text changes; image_build.py changed only by a comment. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; the sentence that a queued job fails once its route sampling no longer matches its model's still holds, and the comparison now includes the reasoning literal. Earlier: Self-hosted names (2026-10-06): the runner paragraph on accepted model names now lists the self-hosted name beside the alias. Earlier: Attestation only (viewer time zone, 2026-10-06): no note text changes; the stock-out passages describe how marks are written and ranked, not how the table prints the time. Earlier: Attestation only (round completion spend limit, 2026-10-06): round completion carries a spend limit; no claim in this note moves. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): no note text changes. Earlier: Attestation only (launch spend limit, 2026-10-06): the worker still mints each key with the budget its route row holds; no claim in this note moves. Earlier: Owner deletion (2026-10-06): read only the new run-deletion paragraph against owned_run_deletion, retry_grading_job and run_outputs; seven retention checks pass. No worker deployment or cloud acceptance is attested. Earlier: Image platform (2026-10-05): one paragraph on the non-retryable staging failure for an unrunnable image platform. Earlier: Own-key routes (2026-10-05, PR 737 review): the provider routing paragraph says the runner holds an own-key model to its provider row's shape, not the platform catalog's. Earlier: Own-key routes (2026-10-05): the platform provider routing paragraph says an own-key run names the canonical model and that the runner refuses the retired per-job name. Earlier: Key-funded gateway name (2026-10-05): the platform provider routing section says the runner accepts a job's own ge-ci deployment name and no other job's. Earlier: Host queue only where served (2026-10-05): the startup paragraph and the one-process bullet say the host queue's marker and flock exist only for a worker that serves host, and the control queue relies on the database lease alone. Earlier: EC2 lane retired (2026-10-05): the lane list, the LOCAL_SHIP_LANES list, the source-token paragraph and the image-preparation sentence drop EC2. Earlier: PR 681: only the new conversion storage clarification; wheels use shared CAS, plugin records are retained outside Harbor purge. Storage map (2026-10-05): runner wheels go to the shared CAS, never the batch bucket's sha256/; live transcripts under jobs/<job>/agent/live/ are in the batch bucket and are the only cloud copy; both point at run-submission's map. Earlier: Merge of main (2026-10-05): both sides kept. Self-hosted sampling (2026-10-04): new Sampling kwargs at render section, and the frozen-route check now covers sampling. Earlier: Placement fixture repair (2026-10-04): the direct-launch test helper now selects the synthetic controller policy and checks the composite configured-reference identity before launch. Scope is the new placement-fixture paragraph and replacement of the removed retry-policy ticket link with the current retry-policy architecture note. Earlier: Signed-primary inspection (2026-10-04): the durable-preparation passage now names the signed receipt required for mutable-tag digests and exact rechecks. Scope is that sentence. Missing-key startup (2026-10-04): the runner-policy startup paragraph now describes per-lane configuration isolation and retention. Scope is that paragraph. Earlier: Worker fault recovery (2026-10-03): commit the exact build run before result I/O, tolerate formatted missing-image reasons within the original deadline, and restore charged attempts on permanent unstarted launch failure. Scope is the durable-preparation section. Earlier: Preparation activity runbook (2026-10-03): current histories use job_prepare_once and a wake-aware workflow timer; pre-patch histories replay legacy job_prepare. Added coverage for the workflow file. Earlier: Docs folded into okf (2026-10-03): the source image approval and source-build networking links now point at the OKF notes those pages became (okf/architectures/source-image-approval.md, source-build-network.md). No other text changed. The pointer to docs/testing/linux-ci-diagnosis.md is removed with that file; the sentence it followed is unchanged. Earlier: Docker-lane image pins (2026-10-03): new section on the pinned environment a docker job with frozen aliases launches. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; GPU mixed groups (Sonnet review, PR 641): the GPU run-groups section now says the observer drops a decision shape of the other class; read against placement_observer._settled and service._placement_observer; test_a_mixed_group_never_hands_a_sibling_a_shape_of_the_other_class red then green. Earlier: OKF sweep (2026-10-02): The lane list names docker, gke, gcpbatch and ec2; discard_output reworded to no batch discard; LOCAL_SHIP_LANES names docker, gke and ec2; the backfill command is ge-ingest; the cutover section is labelled the 2026-09-25 rehearsal with a no-downgrade warning; run_phase opens the source token channel only when given a token source, and the shipped phase entry point passes none (run_phase call in gcp_batch/runner.py main), so no deployed lane opens it. Earlier: Merge with main (2026-10-07): main's user profiles change (#768) and this branch's Studio load settings both changed this note; both texts are kept. From main: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph. Earlier: Merge with main (2026-10-07): main's Hugging Face compute credential (#763) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Studio load settings (2026-10-07): added that admission's frozen-route check also fails a queued job whose route froze another KV cache type or other extra arguments, that the automatic load sends the model's remembered settings, and that the live status read stores the loaded model's reported settings."
    method: "Server credential check (2026-10-10): searched the body for upload, /bundles, skill-overlays, credential check and --allow; its upload passages are the worker shipping run output, not task uploads. Not re-read otherwise. Earlier: Searched this note for readiness, trust, admission and task reads; its admission passages describe worker job admission and source-build hosts, which this diff does not change (sandbox admission keeps its rule, now named source_build_admitted). Not re-read otherwise. Earlier: Searched this note's body for launcher, resultKey, onLaunchingChange and selection; nothing here describes the web launcher, so nothing it says changed. The rest of the note was not re-read. Earlier: ge-analyze (2026-10-10): searched the body for analysis and Alembic claims; its downgrade revisions are historical runbook steps. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route and artifacts_digest; the regrade rehash sentences still hold. Not re-read otherwise. Earlier: Searched this note for allowlist, build_network, registry_fetch and daemon policy; its allowlist mention is LocalHarborRunner's child environment, which this diff does not touch. Not re-read otherwise. Earlier: Repo imports (2026-10-10): read the paragraph on served queues against main.py and added the line; the rest was not re-read. Earlier: Local gate judge effort: searched this note for effort, ge push, task validate and local gate; it describes none of them, and this branch changes only the CLI's local gate and one ge-core lookup. Nothing here changed. Earlier: Repo sources (2026-10-10): the dependency change is a frontmatter stamp with no body edit. Not re-read otherwise. Earlier: Per-user upload slots (2026-10-09): searched this note for overlay and upload; its overlay passages describe the claim path materialising overlays for a run, not how an upload is admitted, so the upload-slot sentence moves no claim here. The body was not otherwise re-read. Earlier: Skill overlays (2026-10-08): read that paragraph against JobService._bound_bundle_cache and jobs.prepare_task_job; test_the_cache_sweep_keeps_the_skill_overlay_a_live_job_names failed before the protection change and passes after. The rest of the note was not re-read. Earlier: On-demand agent hosts (2026-10-08): read the paragraph against local_runner._render_config, gcp_batch/runner.py (it builds a LocalHarborRunner with source_image_builds) and harness_hosts.py. The rest of the note was not re-read. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: read the worker start paragraph naming the five-minute round-registry sweep; its schedule and job are unchanged. The rest of the note was not re-read. Earlier: Completed round ids (2026-10-08): read the added clause against schedules.py and JobService.register_completed_rounds; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Gateway pick past the page (2026-10-07): Attestation only: searched this note for launch-gate, embedded page, agentOffersGatewayModel, harness-routing, run-setup, truncated, targetIsCurrent, runTargetRefusal and gateway_models; it names none, and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none (its only 'profile' is HarnessLiveProfile), and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Attestation only (local image platform review fixes, 2026-10-06): image_build.py gains one three-line comment in _dependency_platform and no behaviour; searched each note for --platform, per-stage and selector. per-task-image-builds.md's platform paragraph already states the intersection the comment sits in; the other notes name none of it. The bodies were not otherwise re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): read the paragraph on sampling kwargs and the queued-job check against sampling_kwargs.py and studio_admission._frozen_route_refusal; the body was not otherwise re-read. Earlier: Self-hosted names (2026-10-06): read that paragraph against local_runner._gateway_delivery and model_shapes.names_self_hosted_model; the rest of the note was not re-read. Earlier: Attestation only (viewer time zone, 2026-10-06): read the stock-out paragraphs (run-group placement) for any statement about the displayed clock; there is none. The body was not otherwise re-read. Earlier: Attestation only (round completion spend limit, 2026-10-06): required because run-submission.md changed two sentences on round completion; searched this body for round completion, complete this round, max_spend and spend limit: no hits, so no claim moves. Earlier: Skill2Env integration (2026-10-06): read only the Skill2Env passage against JobService cancellation, admission and API plugin callbacks; 379 scoped worker, API lifecycle and migration checks passed after nine new controls failed before the fix. The runbook requires the current Alembic head and retains the hosted-admission limitation. No live cloud acceptance or whole-note verification is attested. Earlier: Attestation only (launch spend limit, 2026-10-06): run-submission.md gains a section on a launch's own per-task gateway spend limit; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461: the hits are the preparation hold budget, the placement budget and continue-until-budget, none about a run's gateway budget. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): ALEMBIC_HEAD moved to a merge revision with no schema operations; searched the body for alembic, schema, migration and head; the only revision named (0a0bcd627c72) is the historical cutover revision, not the head. Earlier: Owner deletion (2026-10-06): read only the new run-deletion paragraph against owned_run_deletion, retry_grading_job and run_outputs; seven retention checks pass. No worker deployment or cloud acceptance is attested. Earlier: Image platform (2026-10-05): read the new paragraph against the LocalImageUnavailable handler in ge_worker/service.py; attests that mapping only. Earlier: Own-key routes (2026-10-05, PR 737 review): read against LocalHarborRunner._gateway_delivery, litellm_byok_provider_for_model and ModelProvider.admits_model; test_an_own_key_model_the_provider_row_admits_passes_the_runner fails on e38700c93 and passes here. Earlier: Own-key routes (2026-10-05): read the paragraph against LocalHarborRunner._gateway_delivery, is_platform_gateway_model and _litellm_byok_intent; test_the_runner_accepts_the_route_a_key_funded_launch_stores passes for DeepSeek and CheaperInference with the canonical model, and test_a_job_cannot_name_a_gateway_entry_by_its_nickname passes. Earlier: Key-funded gateway name (2026-10-05): read that paragraph against LocalHarborRunner._gateway_delivery and model_shapes.job_deployment_alias; test_a_key_funded_job_reaches_its_own_gateway_deployment red then green, test_a_job_cannot_name_another_jobs_gateway_deployment passes. No real key-funded run has completed yet. Earlier: Host queue only where served (2026-10-05): read against ge_worker/main.py (host_queue_for, served_queues, locked_queues, run), instance_lock.py, activities.py (start catches KeyError) and lanes.task_queue_for; test_the_hosted_worker_starts_without_touching_its_work_dir, test_only_the_host_queue_is_locked and test_a_host_lane_job_cannot_be_routed_without_a_host_queue pass. Earlier: EC2 lane retired (2026-10-05): read against ge_core/lanes.py, run_outputs.LOCAL_SHIP_LANES, gcp_batch/runner.py run_phase and ge_worker/service.py _prepare_runner_image (test_host_vm_skips_image_preparation_but_image_vm_requires_capability). Earlier: Read only that clarification against Skill2Env _launch/object_name/runtime and run_purge eligible_jobs_query. No cloud acceptance, deletion or whole-note verification is attested. Read 'Runner code ships per job' against gcp_batch_runner._code_env (clients.tree_cas) and the live-relay paragraph against live_relay.live_prefix (jobs/<id>/<phase>/live/). Earlier: Merge of main (2026-10-05): read the placement-fixture paragraph against test_placement_decision._launch as merged (select_runner_policy before _prepare_runner_image, composite preparation_identity asserted). Self-hosted sampling (2026-10-04): read against adapters/local_runner.py _render_config, harbor/sampling_kwargs.py split_sampling_kwargs and worker studio_admission.py _frozen_route_refusal. Earlier: Read the placement-fixture paragraph against test_placement_decision._launch, testing.select_runner_policy and service._runner_policy_identity. Current main reproduces 29 failures in the placement suites, including one alone on a fresh database; the repaired fixture passes all 159 placement and selected-policy checks. Earlier: Read against GcpBatchRunner._runner_image/inspect_runner_image and the worker inspection calls; 542 adapter, worker, policy and API checks pass, including a constructor-shaped fixture correction. The unsigned registry reproduction fails before the gate; no new cloud task is attested here. Actual ge_worker.main exited before the fix with a missing publication public key and started both shared/control pollers after it; Temporal confirmed the PID on all four workflow/activity queues. The 97 preparation, selected-policy, checkpoint and control-lease checks passed, including two failing-before SQL retention cases and an unexpected-error control. This attests only the startup paragraph. Earlier: Current combined checkout: 1,042 adapter, worker, SQL-policy, migration and Temporal checks passed in 86.85 seconds on the owned ge_test_runner636_final database; 43 focused restart, fault and policy checks also passed. This attests only the runner-preparation changes; current-head cloud acceptance is checked separately. Earlier: Read the changed durable-preparation passages against _prepare_runner_image and claim_and_launch. The parent checkout passes 78 focused worker tests, including independent SQL recovery reads, lost-owner fencing and first/final-attempt restoration. No cloud trial, deployment or whole-note verification is attested. Earlier: Read only the PREPARE passage against JobWorkflow.run/_pause, JobActivities.prepare/prepare_once and JobService.prepare/_check_image_publish at 82c93e6; IMAGE_PUBLISH_LOOK_SECONDS is 10. No runtime tests run for this documentation-only change. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Docker-lane image pins (2026-10-03): new section read against local_runner._render_config (aliases only) and pinned_environment (effective_services, pin_overlay, the pending pin in _run_docker_compose_command); a live bun-server-bench oracle run on this box wrote pinned-images-tests.json and scored 1. Earlier: launch identity review: Read ADMIT-to-LAUNCH identity invalidation and existing pending deferral against source and SQL-backed first/final-attempt recovery tests; the original timeout and permanent refusal guards remain. Earlier: runner preparation review: Read final launch transient hold and deferred-attempt restoration, GCP owner-client acquire/discard/close and shared-SQL checkpoint paths against source; their focused regressions passed. Preparation policy now follows bootstrap image lanes, while host-driven EC2 remains in VM capacity accounting. Refused-downgrade fixtures isolate autocommitted schema effects without changing migration guards. Earlier: Local Docker public digests (2026-10-02): attestation only: local_runner._stage_frozen_images is unchanged except its docstring; the worker's LocalImageUnavailable classification and claim path are untouched. Earlier: GPU mixed groups (Sonnet review, PR 641): the GPU run-groups section now says the observer drops a decision shape of the other class; read against placement_observer._settled and service._placement_observer; test_a_mixed_group_never_hands_a_sibling_a_shape_of_the_other_class red then green. Earlier: U9 (2026-10-02): read against handle.tree_location and GcpBatchHandle.trees, manifest.tree_cas, gcp_batch/runner.run_phase (tree_cas writes, legacy source fallback), GcpBatchRunner._tree_store/_code_env/_materialise_digest, factory tree_cas, job_logs.phase_storage, content_store_sweep.configured_content_stores, infra/gcpbatch runner_cas_trees/worker_cas_trees/worker_cas_read; -cas versioning and lifecycle read live; test_gcp_batch_trees.py, the two run_phase tree tests, test_phase_trees_open_where_the_handle_says, test_the_batch_bucket_leaves_the_sweep_once_its_trees_are_migrated and cas_trees.tftest.hcl red then green. Earlier: OKF sweep (2026-10-02): read the lane, discard, LOCAL_SHIP_LANES, backfill, cutover and token channel passages against ge_worker/service.py _discard_run_output, ge_core/lanes.py, services/api run_outputs.py, services/api pyproject.toml and cli.py, the temporal_job_execution migration chain and ge_core/gcp_batch/runner.py. Earlier: Read against LocalHarborRunner._child_env/_has_home and images/control-plane/Dockerfile (useradd ge 65532, /home/ge). Earlier: Read against LocalHarborRunner._child_env; test_harbor_gets_a_per_job_home_when_the_worker_has_none red then green; local runner + EC2 suites 186 passed. Earlier: CLI model listing (2026-10-02): the Schedule list names cli-model-listing; read against ge_worker/cli_model_listing.py (run_listing_sweep, _list_one, _write), schedules.py, service.py list_cli_models, settings.py cli_model_listing_concurrency and config.py cli_model_listing_enabled; test_cli_model_listing and test_schedules green. Earlier: PR 766 feedback: read changed Studio sections against nonblocking reservation, live verification, model identity and worker admission regressions; then as before: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none (its only 'profile' is HarnessLiveProfile), and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Studio load settings (2026-10-07): read that paragraph against worker studio_admission.py (_frozen_route_refusal, _auto_load_options, _refresh_lane_facts) and test_studio_admission_load.py. The rest of the runbook was not re-read."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T02:00:00Z"
    details: "Attestation only (run readiness): no note text changes; run-submission.md gained one paragraph on run_readiness on task reads. Earlier: Attestation only (result key, 2026-10-11): run-submission.md's launch-hold section gained the launcher's resultKey, a web-only change. Earlier: Attestation only (ge-analyze, 2026-10-10): run-submission.md gained an attestation for the analyses rename; nothing this note describes changed. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): run-submission.md, which this note depends on, now says an unchanged-judge regrade keeps only its judge's route and that bounded_tree_digest admits in-tree symlinks; nothing this note describes changed. Earlier: Attestation only (allowlist registry fetches): no note text changes. Earlier: Repo imports (2026-10-10): main.py registers RepoImportWorkflow and its three activities on the control queue's worker; the paragraph on what the control queue serves now says so. Earlier: Attestation only (local gate judge effort): no note text changes; run-submission.md gained a sentence on --judge-effort. Earlier: Attestation only (repo sources, 2026-10-10): run-submission.md, which this note depends on, gained only an attestation stamp; nothing this note describes changed. Earlier: Attestation only (per-user upload slots, 2026-10-09): no note text changes; run-submission.md gained one sentence on the skill-overlay upload holding an upload slot. Earlier: Skill overlays (2026-10-08): the Bundle cache paragraph now says a live job's skill overlay is protected from eviction and that prepare_task_job materialises overlays beside the bundles. Earlier: On-demand agent hosts (2026-10-08): the source-build section gains a paragraph on derived agent hosts for every offered harness. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; run-submission's leaderboard paragraph now says a round is keyed by its model and may be completed under another judge. Earlier: Completed round ids (2026-10-08): the startup paragraph's Schedule list adds the five-minute round-registry. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: Gateway pick past the page (2026-10-07): Attestation only: no note text changes; run-submission.md gained one paragraph in its launch-gate section about a gateway pick past the roster's embedded page. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph. Earlier: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (local image platform review fixes, 2026-10-06): no note text changes; image_build.py changed only by a comment. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; the sentence that a queued job fails once its route sampling no longer matches its model's still holds, and the comparison now includes the reasoning literal. Earlier: Self-hosted names (2026-10-06): the runner paragraph on accepted model names now lists the self-hosted name beside the alias. Earlier: Attestation only (viewer time zone, 2026-10-06): no note text changes; the stock-out passages describe how marks are written and ranked, not how the table prints the time. Earlier: Attestation only (round completion spend limit, 2026-10-06): round completion carries a spend limit; no claim in this note moves. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): no note text changes. Earlier: Attestation only (launch spend limit, 2026-10-06): the worker still mints each key with the budget its route row holds; no claim in this note moves. Earlier: Owner deletion (2026-10-06): read only the new run-deletion paragraph against owned_run_deletion, retry_grading_job and run_outputs; seven retention checks pass. No worker deployment or cloud acceptance is attested. Earlier: Image platform (2026-10-05): one paragraph on the non-retryable staging failure for an unrunnable image platform. Earlier: Own-key routes (2026-10-05, PR 737 review): the provider routing paragraph says the runner holds an own-key model to its provider row's shape, not the platform catalog's. Earlier: Own-key routes (2026-10-05): the platform provider routing paragraph says an own-key run names the canonical model and that the runner refuses the retired per-job name. Earlier: Key-funded gateway name (2026-10-05): the platform provider routing section says the runner accepts a job's own ge-ci deployment name and no other job's. Earlier: Host queue only where served (2026-10-05): the startup paragraph and the one-process bullet say the host queue's marker and flock exist only for a worker that serves host, and the control queue relies on the database lease alone. Earlier: EC2 lane retired (2026-10-05): the lane list, the LOCAL_SHIP_LANES list, the source-token paragraph and the image-preparation sentence drop EC2. Earlier: PR 681: only the new conversion storage clarification; wheels use shared CAS, plugin records are retained outside Harbor purge. Storage map (2026-10-05): runner wheels go to the shared CAS, never the batch bucket's sha256/; live transcripts under jobs/<job>/agent/live/ are in the batch bucket and are the only cloud copy; both point at run-submission's map. Earlier: Merge of main (2026-10-05): both sides kept. Self-hosted sampling (2026-10-04): new Sampling kwargs at render section, and the frozen-route check now covers sampling. Earlier: Placement fixture repair (2026-10-04): the direct-launch test helper now selects the synthetic controller policy and checks the composite configured-reference identity before launch. Scope is the new placement-fixture paragraph and replacement of the removed retry-policy ticket link with the current retry-policy architecture note. Earlier: Signed-primary inspection (2026-10-04): the durable-preparation passage now names the signed receipt required for mutable-tag digests and exact rechecks. Scope is that sentence. Missing-key startup (2026-10-04): the runner-policy startup paragraph now describes per-lane configuration isolation and retention. Scope is that paragraph. Earlier: Worker fault recovery (2026-10-03): commit the exact build run before result I/O, tolerate formatted missing-image reasons within the original deadline, and restore charged attempts on permanent unstarted launch failure. Scope is the durable-preparation section. Earlier: Preparation activity runbook (2026-10-03): current histories use job_prepare_once and a wake-aware workflow timer; pre-patch histories replay legacy job_prepare. Added coverage for the workflow file. Earlier: Docs folded into okf (2026-10-03): the source image approval and source-build networking links now point at the OKF notes those pages became (okf/architectures/source-image-approval.md, source-build-network.md). No other text changed. The pointer to docs/testing/linux-ci-diagnosis.md is removed with that file; the sentence it followed is unchanged. Earlier: Docker-lane image pins (2026-10-03): new section on the pinned environment a docker job with frozen aliases launches. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; GPU mixed groups (Sonnet review, PR 641): the GPU run-groups section now says the observer drops a decision shape of the other class; read against placement_observer._settled and service._placement_observer; test_a_mixed_group_never_hands_a_sibling_a_shape_of_the_other_class red then green. Earlier: OKF sweep (2026-10-02): The lane list names docker, gke, gcpbatch and ec2; discard_output reworded to no batch discard; LOCAL_SHIP_LANES names docker, gke and ec2; the backfill command is ge-ingest; the cutover section is labelled the 2026-09-25 rehearsal with a no-downgrade warning; run_phase opens the source token channel only when given a token source, and the shipped phase entry point passes none (run_phase call in gcp_batch/runner.py main), so no deployed lane opens it. Earlier: Merge with main (2026-10-07): main's user profiles change (#768) and this branch's Studio load settings both changed this note; both texts are kept. From main: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph. Earlier: Merge with main (2026-10-07): main's Hugging Face compute credential (#763) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Studio load settings (2026-10-07): added that admission's frozen-route check also fails a queued job whose route froze another KV cache type or other extra arguments, that the automatic load sends the model's remembered settings, and that the live status read stores the loaded model's reported settings."
    method: "Searched this note for readiness, trust, admission and task reads; its admission passages describe worker job admission and source-build hosts, which this diff does not change (sandbox admission keeps its rule, now named source_build_admitted). Not re-read otherwise. Earlier: Searched this note's body for launcher, resultKey, onLaunchingChange and selection; nothing here describes the web launcher, so nothing it says changed. The rest of the note was not re-read. Earlier: ge-analyze (2026-10-10): searched the body for analysis and Alembic claims; its downgrade revisions are historical runbook steps. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route and artifacts_digest; the regrade rehash sentences still hold. Not re-read otherwise. Earlier: Searched this note for allowlist, build_network, registry_fetch and daemon policy; its allowlist mention is LocalHarborRunner's child environment, which this diff does not touch. Not re-read otherwise. Earlier: Repo imports (2026-10-10): read the paragraph on served queues against main.py and added the line; the rest was not re-read. Earlier: Local gate judge effort: searched this note for effort, ge push, task validate and local gate; it describes none of them, and this branch changes only the CLI's local gate and one ge-core lookup. Nothing here changed. Earlier: Repo sources (2026-10-10): the dependency change is a frontmatter stamp with no body edit. Not re-read otherwise. Earlier: Per-user upload slots (2026-10-09): searched this note for overlay and upload; its overlay passages describe the claim path materialising overlays for a run, not how an upload is admitted, so the upload-slot sentence moves no claim here. The body was not otherwise re-read. Earlier: Skill overlays (2026-10-08): read that paragraph against JobService._bound_bundle_cache and jobs.prepare_task_job; test_the_cache_sweep_keeps_the_skill_overlay_a_live_job_names failed before the protection change and passes after. The rest of the note was not re-read. Earlier: On-demand agent hosts (2026-10-08): read the paragraph against local_runner._render_config, gcp_batch/runner.py (it builds a LocalHarborRunner with source_image_builds) and harness_hosts.py. The rest of the note was not re-read. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: read the worker start paragraph naming the five-minute round-registry sweep; its schedule and job are unchanged. The rest of the note was not re-read. Earlier: Completed round ids (2026-10-08): read the added clause against schedules.py and JobService.register_completed_rounds; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Gateway pick past the page (2026-10-07): Attestation only: searched this note for launch-gate, embedded page, agentOffersGatewayModel, harness-routing, run-setup, truncated, targetIsCurrent, runTargetRefusal and gateway_models; it names none, and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none (its only 'profile' is HarnessLiveProfile), and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Attestation only (local image platform review fixes, 2026-10-06): image_build.py gains one three-line comment in _dependency_platform and no behaviour; searched each note for --platform, per-stage and selector. per-task-image-builds.md's platform paragraph already states the intersection the comment sits in; the other notes name none of it. The bodies were not otherwise re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): read the paragraph on sampling kwargs and the queued-job check against sampling_kwargs.py and studio_admission._frozen_route_refusal; the body was not otherwise re-read. Earlier: Self-hosted names (2026-10-06): read that paragraph against local_runner._gateway_delivery and model_shapes.names_self_hosted_model; the rest of the note was not re-read. Earlier: Attestation only (viewer time zone, 2026-10-06): read the stock-out paragraphs (run-group placement) for any statement about the displayed clock; there is none. The body was not otherwise re-read. Earlier: Attestation only (round completion spend limit, 2026-10-06): required because run-submission.md changed two sentences on round completion; searched this body for round completion, complete this round, max_spend and spend limit: no hits, so no claim moves. Earlier: Skill2Env integration (2026-10-06): read only the Skill2Env passage against JobService cancellation, admission and API plugin callbacks; 379 scoped worker, API lifecycle and migration checks passed after nine new controls failed before the fix. The runbook requires the current Alembic head and retains the hosted-admission limitation. No live cloud acceptance or whole-note verification is attested. Earlier: Attestation only (launch spend limit, 2026-10-06): run-submission.md gains a section on a launch's own per-task gateway spend limit; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461: the hits are the preparation hold budget, the placement budget and continue-until-budget, none about a run's gateway budget. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): ALEMBIC_HEAD moved to a merge revision with no schema operations; searched the body for alembic, schema, migration and head; the only revision named (0a0bcd627c72) is the historical cutover revision, not the head. Earlier: Owner deletion (2026-10-06): read only the new run-deletion paragraph against owned_run_deletion, retry_grading_job and run_outputs; seven retention checks pass. No worker deployment or cloud acceptance is attested. Earlier: Image platform (2026-10-05): read the new paragraph against the LocalImageUnavailable handler in ge_worker/service.py; attests that mapping only. Earlier: Own-key routes (2026-10-05, PR 737 review): read against LocalHarborRunner._gateway_delivery, litellm_byok_provider_for_model and ModelProvider.admits_model; test_an_own_key_model_the_provider_row_admits_passes_the_runner fails on e38700c93 and passes here. Earlier: Own-key routes (2026-10-05): read the paragraph against LocalHarborRunner._gateway_delivery, is_platform_gateway_model and _litellm_byok_intent; test_the_runner_accepts_the_route_a_key_funded_launch_stores passes for DeepSeek and CheaperInference with the canonical model, and test_a_job_cannot_name_a_gateway_entry_by_its_nickname passes. Earlier: Key-funded gateway name (2026-10-05): read that paragraph against LocalHarborRunner._gateway_delivery and model_shapes.job_deployment_alias; test_a_key_funded_job_reaches_its_own_gateway_deployment red then green, test_a_job_cannot_name_another_jobs_gateway_deployment passes. No real key-funded run has completed yet. Earlier: Host queue only where served (2026-10-05): read against ge_worker/main.py (host_queue_for, served_queues, locked_queues, run), instance_lock.py, activities.py (start catches KeyError) and lanes.task_queue_for; test_the_hosted_worker_starts_without_touching_its_work_dir, test_only_the_host_queue_is_locked and test_a_host_lane_job_cannot_be_routed_without_a_host_queue pass. Earlier: EC2 lane retired (2026-10-05): read against ge_core/lanes.py, run_outputs.LOCAL_SHIP_LANES, gcp_batch/runner.py run_phase and ge_worker/service.py _prepare_runner_image (test_host_vm_skips_image_preparation_but_image_vm_requires_capability). Earlier: Read only that clarification against Skill2Env _launch/object_name/runtime and run_purge eligible_jobs_query. No cloud acceptance, deletion or whole-note verification is attested. Read 'Runner code ships per job' against gcp_batch_runner._code_env (clients.tree_cas) and the live-relay paragraph against live_relay.live_prefix (jobs/<id>/<phase>/live/). Earlier: Merge of main (2026-10-05): read the placement-fixture paragraph against test_placement_decision._launch as merged (select_runner_policy before _prepare_runner_image, composite preparation_identity asserted). Self-hosted sampling (2026-10-04): read against adapters/local_runner.py _render_config, harbor/sampling_kwargs.py split_sampling_kwargs and worker studio_admission.py _frozen_route_refusal. Earlier: Read the placement-fixture paragraph against test_placement_decision._launch, testing.select_runner_policy and service._runner_policy_identity. Current main reproduces 29 failures in the placement suites, including one alone on a fresh database; the repaired fixture passes all 159 placement and selected-policy checks. Earlier: Read against GcpBatchRunner._runner_image/inspect_runner_image and the worker inspection calls; 542 adapter, worker, policy and API checks pass, including a constructor-shaped fixture correction. The unsigned registry reproduction fails before the gate; no new cloud task is attested here. Actual ge_worker.main exited before the fix with a missing publication public key and started both shared/control pollers after it; Temporal confirmed the PID on all four workflow/activity queues. The 97 preparation, selected-policy, checkpoint and control-lease checks passed, including two failing-before SQL retention cases and an unexpected-error control. This attests only the startup paragraph. Earlier: Current combined checkout: 1,042 adapter, worker, SQL-policy, migration and Temporal checks passed in 86.85 seconds on the owned ge_test_runner636_final database; 43 focused restart, fault and policy checks also passed. This attests only the runner-preparation changes; current-head cloud acceptance is checked separately. Earlier: Read the changed durable-preparation passages against _prepare_runner_image and claim_and_launch. The parent checkout passes 78 focused worker tests, including independent SQL recovery reads, lost-owner fencing and first/final-attempt restoration. No cloud trial, deployment or whole-note verification is attested. Earlier: Read only the PREPARE passage against JobWorkflow.run/_pause, JobActivities.prepare/prepare_once and JobService.prepare/_check_image_publish at 82c93e6; IMAGE_PUBLISH_LOOK_SECONDS is 10. No runtime tests run for this documentation-only change. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Docker-lane image pins (2026-10-03): new section read against local_runner._render_config (aliases only) and pinned_environment (effective_services, pin_overlay, the pending pin in _run_docker_compose_command); a live bun-server-bench oracle run on this box wrote pinned-images-tests.json and scored 1. Earlier: launch identity review: Read ADMIT-to-LAUNCH identity invalidation and existing pending deferral against source and SQL-backed first/final-attempt recovery tests; the original timeout and permanent refusal guards remain. Earlier: runner preparation review: Read final launch transient hold and deferred-attempt restoration, GCP owner-client acquire/discard/close and shared-SQL checkpoint paths against source; their focused regressions passed. Preparation policy now follows bootstrap image lanes, while host-driven EC2 remains in VM capacity accounting. Refused-downgrade fixtures isolate autocommitted schema effects without changing migration guards. Earlier: Local Docker public digests (2026-10-02): attestation only: local_runner._stage_frozen_images is unchanged except its docstring; the worker's LocalImageUnavailable classification and claim path are untouched. Earlier: GPU mixed groups (Sonnet review, PR 641): the GPU run-groups section now says the observer drops a decision shape of the other class; read against placement_observer._settled and service._placement_observer; test_a_mixed_group_never_hands_a_sibling_a_shape_of_the_other_class red then green. Earlier: U9 (2026-10-02): read against handle.tree_location and GcpBatchHandle.trees, manifest.tree_cas, gcp_batch/runner.run_phase (tree_cas writes, legacy source fallback), GcpBatchRunner._tree_store/_code_env/_materialise_digest, factory tree_cas, job_logs.phase_storage, content_store_sweep.configured_content_stores, infra/gcpbatch runner_cas_trees/worker_cas_trees/worker_cas_read; -cas versioning and lifecycle read live; test_gcp_batch_trees.py, the two run_phase tree tests, test_phase_trees_open_where_the_handle_says, test_the_batch_bucket_leaves_the_sweep_once_its_trees_are_migrated and cas_trees.tftest.hcl red then green. Earlier: OKF sweep (2026-10-02): read the lane, discard, LOCAL_SHIP_LANES, backfill, cutover and token channel passages against ge_worker/service.py _discard_run_output, ge_core/lanes.py, services/api run_outputs.py, services/api pyproject.toml and cli.py, the temporal_job_execution migration chain and ge_core/gcp_batch/runner.py. Earlier: Read against LocalHarborRunner._child_env/_has_home and images/control-plane/Dockerfile (useradd ge 65532, /home/ge). Earlier: Read against LocalHarborRunner._child_env; test_harbor_gets_a_per_job_home_when_the_worker_has_none red then green; local runner + EC2 suites 186 passed. Earlier: CLI model listing (2026-10-02): the Schedule list names cli-model-listing; read against ge_worker/cli_model_listing.py (run_listing_sweep, _list_one, _write), schedules.py, service.py list_cli_models, settings.py cli_model_listing_concurrency and config.py cli_model_listing_enabled; test_cli_model_listing and test_schedules green. Earlier: PR 766 feedback: read changed Studio sections against nonblocking reservation, live verification, model identity and worker admission regressions; then as before: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none (its only 'profile' is HarnessLiveProfile), and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Studio load settings (2026-10-07): read that paragraph against worker studio_admission.py (_frozen_route_refusal, _auto_load_options, _refresh_lane_facts) and test_studio_admission_load.py. The rest of the runbook was not re-read."
    status: pass
  - by: "claude/benchmark-all-runs"
    at: "2026-10-11T12:00:00Z"
    details: "Attestation only (custom benchmark runs filter, 2026-10-11): run-submission.md gained a section on the custom_benchmark filter of GET /runs and /runs/active; the worker loop is unchanged."
    method: "Searched this note for runs.py, list_runs and GET /runs; it describes the worker, not run listing reads."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T01:30:00Z"
    details: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): run-submission.md, which this note depends on, now says an unchanged-judge regrade keeps only its judge's route and that bounded_tree_digest admits in-tree symlinks; nothing this note describes changed. Earlier: Attestation only (allowlist registry fetches): no note text changes. Earlier: Repo imports (2026-10-10): main.py registers RepoImportWorkflow and its three activities on the control queue's worker; the paragraph on what the control queue serves now says so. Earlier: Attestation only (local gate judge effort): no note text changes; run-submission.md gained a sentence on --judge-effort. Earlier: Attestation only (repo sources, 2026-10-10): run-submission.md, which this note depends on, gained only an attestation stamp; nothing this note describes changed. Earlier: Attestation only (per-user upload slots, 2026-10-09): no note text changes; run-submission.md gained one sentence on the skill-overlay upload holding an upload slot. Earlier: Skill overlays (2026-10-08): the Bundle cache paragraph now says a live job's skill overlay is protected from eviction and that prepare_task_job materialises overlays beside the bundles. Earlier: On-demand agent hosts (2026-10-08): the source-build section gains a paragraph on derived agent hosts for every offered harness. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; run-submission's leaderboard paragraph now says a round is keyed by its model and may be completed under another judge. Earlier: Completed round ids (2026-10-08): the startup paragraph's Schedule list adds the five-minute round-registry. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: Gateway pick past the page (2026-10-07): Attestation only: no note text changes; run-submission.md gained one paragraph in its launch-gate section about a gateway pick past the roster's embedded page. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph. Earlier: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (local image platform review fixes, 2026-10-06): no note text changes; image_build.py changed only by a comment. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; the sentence that a queued job fails once its route sampling no longer matches its model's still holds, and the comparison now includes the reasoning literal. Earlier: Self-hosted names (2026-10-06): the runner paragraph on accepted model names now lists the self-hosted name beside the alias. Earlier: Attestation only (viewer time zone, 2026-10-06): no note text changes; the stock-out passages describe how marks are written and ranked, not how the table prints the time. Earlier: Attestation only (round completion spend limit, 2026-10-06): round completion carries a spend limit; no claim in this note moves. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): no note text changes. Earlier: Attestation only (launch spend limit, 2026-10-06): the worker still mints each key with the budget its route row holds; no claim in this note moves. Earlier: Owner deletion (2026-10-06): read only the new run-deletion paragraph against owned_run_deletion, retry_grading_job and run_outputs; seven retention checks pass. No worker deployment or cloud acceptance is attested. Earlier: Image platform (2026-10-05): one paragraph on the non-retryable staging failure for an unrunnable image platform. Earlier: Own-key routes (2026-10-05, PR 737 review): the provider routing paragraph says the runner holds an own-key model to its provider row's shape, not the platform catalog's. Earlier: Own-key routes (2026-10-05): the platform provider routing paragraph says an own-key run names the canonical model and that the runner refuses the retired per-job name. Earlier: Key-funded gateway name (2026-10-05): the platform provider routing section says the runner accepts a job's own ge-ci deployment name and no other job's. Earlier: Host queue only where served (2026-10-05): the startup paragraph and the one-process bullet say the host queue's marker and flock exist only for a worker that serves host, and the control queue relies on the database lease alone. Earlier: EC2 lane retired (2026-10-05): the lane list, the LOCAL_SHIP_LANES list, the source-token paragraph and the image-preparation sentence drop EC2. Earlier: PR 681: only the new conversion storage clarification; wheels use shared CAS, plugin records are retained outside Harbor purge. Storage map (2026-10-05): runner wheels go to the shared CAS, never the batch bucket's sha256/; live transcripts under jobs/<job>/agent/live/ are in the batch bucket and are the only cloud copy; both point at run-submission's map. Earlier: Merge of main (2026-10-05): both sides kept. Self-hosted sampling (2026-10-04): new Sampling kwargs at render section, and the frozen-route check now covers sampling. Earlier: Placement fixture repair (2026-10-04): the direct-launch test helper now selects the synthetic controller policy and checks the composite configured-reference identity before launch. Scope is the new placement-fixture paragraph and replacement of the removed retry-policy ticket link with the current retry-policy architecture note. Earlier: Signed-primary inspection (2026-10-04): the durable-preparation passage now names the signed receipt required for mutable-tag digests and exact rechecks. Scope is that sentence. Missing-key startup (2026-10-04): the runner-policy startup paragraph now describes per-lane configuration isolation and retention. Scope is that paragraph. Earlier: Worker fault recovery (2026-10-03): commit the exact build run before result I/O, tolerate formatted missing-image reasons within the original deadline, and restore charged attempts on permanent unstarted launch failure. Scope is the durable-preparation section. Earlier: Preparation activity runbook (2026-10-03): current histories use job_prepare_once and a wake-aware workflow timer; pre-patch histories replay legacy job_prepare. Added coverage for the workflow file. Earlier: Docs folded into okf (2026-10-03): the source image approval and source-build networking links now point at the OKF notes those pages became (okf/architectures/source-image-approval.md, source-build-network.md). No other text changed. The pointer to docs/testing/linux-ci-diagnosis.md is removed with that file; the sentence it followed is unchanged. Earlier: Docker-lane image pins (2026-10-03): new section on the pinned environment a docker job with frozen aliases launches. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; GPU mixed groups (Sonnet review, PR 641): the GPU run-groups section now says the observer drops a decision shape of the other class; read against placement_observer._settled and service._placement_observer; test_a_mixed_group_never_hands_a_sibling_a_shape_of_the_other_class red then green. Earlier: OKF sweep (2026-10-02): The lane list names docker, gke, gcpbatch and ec2; discard_output reworded to no batch discard; LOCAL_SHIP_LANES names docker, gke and ec2; the backfill command is ge-ingest; the cutover section is labelled the 2026-09-25 rehearsal with a no-downgrade warning; run_phase opens the source token channel only when given a token source, and the shipped phase entry point passes none (run_phase call in gcp_batch/runner.py main), so no deployed lane opens it. Earlier: Merge with main (2026-10-07): main's user profiles change (#768) and this branch's Studio load settings both changed this note; both texts are kept. From main: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph. Earlier: Merge with main (2026-10-07): main's Hugging Face compute credential (#763) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Studio load settings (2026-10-07): added that admission's frozen-route check also fails a queued job whose route froze another KV cache type or other extra arguments, that the automatic load sends the model's remembered settings, and that the live status read stores the loaded model's reported settings."
    method: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route and artifacts_digest; the regrade rehash sentences still hold. Not re-read otherwise. Earlier: Searched this note for allowlist, build_network, registry_fetch and daemon policy; its allowlist mention is LocalHarborRunner's child environment, which this diff does not touch. Not re-read otherwise. Earlier: Repo imports (2026-10-10): read the paragraph on served queues against main.py and added the line; the rest was not re-read. Earlier: Local gate judge effort: searched this note for effort, ge push, task validate and local gate; it describes none of them, and this branch changes only the CLI's local gate and one ge-core lookup. Nothing here changed. Earlier: Repo sources (2026-10-10): the dependency change is a frontmatter stamp with no body edit. Not re-read otherwise. Earlier: Per-user upload slots (2026-10-09): searched this note for overlay and upload; its overlay passages describe the claim path materialising overlays for a run, not how an upload is admitted, so the upload-slot sentence moves no claim here. The body was not otherwise re-read. Earlier: Skill overlays (2026-10-08): read that paragraph against JobService._bound_bundle_cache and jobs.prepare_task_job; test_the_cache_sweep_keeps_the_skill_overlay_a_live_job_names failed before the protection change and passes after. The rest of the note was not re-read. Earlier: On-demand agent hosts (2026-10-08): read the paragraph against local_runner._render_config, gcp_batch/runner.py (it builds a LocalHarborRunner with source_image_builds) and harness_hosts.py. The rest of the note was not re-read. Earlier: Rounds keyed by the model (2026-10-08): Attestation only: read the worker start paragraph naming the five-minute round-registry sweep; its schedule and job are unchanged. The rest of the note was not re-read. Earlier: Completed round ids (2026-10-08): read the added clause against schedules.py and JobService.register_completed_rounds; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Gateway pick past the page (2026-10-07): Attestation only: searched this note for launch-gate, embedded page, agentOffersGatewayModel, harness-routing, run-setup, truncated, targetIsCurrent, runTargetRefusal and gateway_models; it names none, and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none (its only 'profile' is HarnessLiveProfile), and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Attestation only (local image platform review fixes, 2026-10-06): image_build.py gains one three-line comment in _dependency_platform and no behaviour; searched each note for --platform, per-stage and selector. per-task-image-builds.md's platform paragraph already states the intersection the comment sits in; the other notes name none of it. The bodies were not otherwise re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): read the paragraph on sampling kwargs and the queued-job check against sampling_kwargs.py and studio_admission._frozen_route_refusal; the body was not otherwise re-read. Earlier: Self-hosted names (2026-10-06): read that paragraph against local_runner._gateway_delivery and model_shapes.names_self_hosted_model; the rest of the note was not re-read. Earlier: Attestation only (viewer time zone, 2026-10-06): read the stock-out paragraphs (run-group placement) for any statement about the displayed clock; there is none. The body was not otherwise re-read. Earlier: Attestation only (round completion spend limit, 2026-10-06): required because run-submission.md changed two sentences on round completion; searched this body for round completion, complete this round, max_spend and spend limit: no hits, so no claim moves. Earlier: Skill2Env integration (2026-10-06): read only the Skill2Env passage against JobService cancellation, admission and API plugin callbacks; 379 scoped worker, API lifecycle and migration checks passed after nine new controls failed before the fix. The runbook requires the current Alembic head and retains the hosted-admission limitation. No live cloud acceptance or whole-note verification is attested. Earlier: Attestation only (launch spend limit, 2026-10-06): run-submission.md gains a section on a launch's own per-task gateway spend limit; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461: the hits are the preparation hold budget, the placement budget and continue-until-budget, none about a run's gateway budget. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): ALEMBIC_HEAD moved to a merge revision with no schema operations; searched the body for alembic, schema, migration and head; the only revision named (0a0bcd627c72) is the historical cutover revision, not the head. Earlier: Owner deletion (2026-10-06): read only the new run-deletion paragraph against owned_run_deletion, retry_grading_job and run_outputs; seven retention checks pass. No worker deployment or cloud acceptance is attested. Earlier: Image platform (2026-10-05): read the new paragraph against the LocalImageUnavailable handler in ge_worker/service.py; attests that mapping only. Earlier: Own-key routes (2026-10-05, PR 737 review): read against LocalHarborRunner._gateway_delivery, litellm_byok_provider_for_model and ModelProvider.admits_model; test_an_own_key_model_the_provider_row_admits_passes_the_runner fails on e38700c93 and passes here. Earlier: Own-key routes (2026-10-05): read the paragraph against LocalHarborRunner._gateway_delivery, is_platform_gateway_model and _litellm_byok_intent; test_the_runner_accepts_the_route_a_key_funded_launch_stores passes for DeepSeek and CheaperInference with the canonical model, and test_a_job_cannot_name_a_gateway_entry_by_its_nickname passes. Earlier: Key-funded gateway name (2026-10-05): read that paragraph against LocalHarborRunner._gateway_delivery and model_shapes.job_deployment_alias; test_a_key_funded_job_reaches_its_own_gateway_deployment red then green, test_a_job_cannot_name_another_jobs_gateway_deployment passes. No real key-funded run has completed yet. Earlier: Host queue only where served (2026-10-05): read against ge_worker/main.py (host_queue_for, served_queues, locked_queues, run), instance_lock.py, activities.py (start catches KeyError) and lanes.task_queue_for; test_the_hosted_worker_starts_without_touching_its_work_dir, test_only_the_host_queue_is_locked and test_a_host_lane_job_cannot_be_routed_without_a_host_queue pass. Earlier: EC2 lane retired (2026-10-05): read against ge_core/lanes.py, run_outputs.LOCAL_SHIP_LANES, gcp_batch/runner.py run_phase and ge_worker/service.py _prepare_runner_image (test_host_vm_skips_image_preparation_but_image_vm_requires_capability). Earlier: Read only that clarification against Skill2Env _launch/object_name/runtime and run_purge eligible_jobs_query. No cloud acceptance, deletion or whole-note verification is attested. Read 'Runner code ships per job' against gcp_batch_runner._code_env (clients.tree_cas) and the live-relay paragraph against live_relay.live_prefix (jobs/<id>/<phase>/live/). Earlier: Merge of main (2026-10-05): read the placement-fixture paragraph against test_placement_decision._launch as merged (select_runner_policy before _prepare_runner_image, composite preparation_identity asserted). Self-hosted sampling (2026-10-04): read against adapters/local_runner.py _render_config, harbor/sampling_kwargs.py split_sampling_kwargs and worker studio_admission.py _frozen_route_refusal. Earlier: Read the placement-fixture paragraph against test_placement_decision._launch, testing.select_runner_policy and service._runner_policy_identity. Current main reproduces 29 failures in the placement suites, including one alone on a fresh database; the repaired fixture passes all 159 placement and selected-policy checks. Earlier: Read against GcpBatchRunner._runner_image/inspect_runner_image and the worker inspection calls; 542 adapter, worker, policy and API checks pass, including a constructor-shaped fixture correction. The unsigned registry reproduction fails before the gate; no new cloud task is attested here. Actual ge_worker.main exited before the fix with a missing publication public key and started both shared/control pollers after it; Temporal confirmed the PID on all four workflow/activity queues. The 97 preparation, selected-policy, checkpoint and control-lease checks passed, including two failing-before SQL retention cases and an unexpected-error control. This attests only the startup paragraph. Earlier: Current combined checkout: 1,042 adapter, worker, SQL-policy, migration and Temporal checks passed in 86.85 seconds on the owned ge_test_runner636_final database; 43 focused restart, fault and policy checks also passed. This attests only the runner-preparation changes; current-head cloud acceptance is checked separately. Earlier: Read the changed durable-preparation passages against _prepare_runner_image and claim_and_launch. The parent checkout passes 78 focused worker tests, including independent SQL recovery reads, lost-owner fencing and first/final-attempt restoration. No cloud trial, deployment or whole-note verification is attested. Earlier: Read only the PREPARE passage against JobWorkflow.run/_pause, JobActivities.prepare/prepare_once and JobService.prepare/_check_image_publish at 82c93e6; IMAGE_PUBLISH_LOOK_SECONDS is 10. No runtime tests run for this documentation-only change. Earlier: Docs folded into okf (2026-10-03): attestation only for the rest of the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). The validator resolves the new inline links. Earlier: Docker-lane image pins (2026-10-03): new section read against local_runner._render_config (aliases only) and pinned_environment (effective_services, pin_overlay, the pending pin in _run_docker_compose_command); a live bun-server-bench oracle run on this box wrote pinned-images-tests.json and scored 1. Earlier: launch identity review: Read ADMIT-to-LAUNCH identity invalidation and existing pending deferral against source and SQL-backed first/final-attempt recovery tests; the original timeout and permanent refusal guards remain. Earlier: runner preparation review: Read final launch transient hold and deferred-attempt restoration, GCP owner-client acquire/discard/close and shared-SQL checkpoint paths against source; their focused regressions passed. Preparation policy now follows bootstrap image lanes, while host-driven EC2 remains in VM capacity accounting. Refused-downgrade fixtures isolate autocommitted schema effects without changing migration guards. Earlier: Local Docker public digests (2026-10-02): attestation only: local_runner._stage_frozen_images is unchanged except its docstring; the worker's LocalImageUnavailable classification and claim path are untouched. Earlier: GPU mixed groups (Sonnet review, PR 641): the GPU run-groups section now says the observer drops a decision shape of the other class; read against placement_observer._settled and service._placement_observer; test_a_mixed_group_never_hands_a_sibling_a_shape_of_the_other_class red then green. Earlier: U9 (2026-10-02): read against handle.tree_location and GcpBatchHandle.trees, manifest.tree_cas, gcp_batch/runner.run_phase (tree_cas writes, legacy source fallback), GcpBatchRunner._tree_store/_code_env/_materialise_digest, factory tree_cas, job_logs.phase_storage, content_store_sweep.configured_content_stores, infra/gcpbatch runner_cas_trees/worker_cas_trees/worker_cas_read; -cas versioning and lifecycle read live; test_gcp_batch_trees.py, the two run_phase tree tests, test_phase_trees_open_where_the_handle_says, test_the_batch_bucket_leaves_the_sweep_once_its_trees_are_migrated and cas_trees.tftest.hcl red then green. Earlier: OKF sweep (2026-10-02): read the lane, discard, LOCAL_SHIP_LANES, backfill, cutover and token channel passages against ge_worker/service.py _discard_run_output, ge_core/lanes.py, services/api run_outputs.py, services/api pyproject.toml and cli.py, the temporal_job_execution migration chain and ge_core/gcp_batch/runner.py. Earlier: Read against LocalHarborRunner._child_env/_has_home and images/control-plane/Dockerfile (useradd ge 65532, /home/ge). Earlier: Read against LocalHarborRunner._child_env; test_harbor_gets_a_per_job_home_when_the_worker_has_none red then green; local runner + EC2 suites 186 passed. Earlier: CLI model listing (2026-10-02): the Schedule list names cli-model-listing; read against ge_worker/cli_model_listing.py (run_listing_sweep, _list_one, _write), schedules.py, service.py list_cli_models, settings.py cli_model_listing_concurrency and config.py cli_model_listing_enabled; test_cli_model_listing and test_schedules green. Earlier: PR 766 feedback: read changed Studio sections against nonblocking reservation, live verification, model identity and worker admission regressions; then as before: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none (its only 'profile' is HarnessLiveProfile), and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Studio load settings (2026-10-07): read that paragraph against worker studio_admission.py (_frozen_route_refusal, _auto_load_options, _refresh_lane_facts) and test_studio_admission_load.py. The rest of the runbook was not re-read."
    status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/temporal-orchestration.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
implements:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
supersedes: []
covers:
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "services/worker/src/ge_worker/*.py"
  - "services/worker/src/ge_worker/workflows/job_workflow.py"
  - "packages/ge-core/src/ge_core/source_token_channel.py"
  - "packages/ge-core/src/ge_core/adapters/factory.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
  - "services/api/src/ge_api/services/sandbox.py"
---

# Evaluation Jobs on Temporal Workflows

## Implemented path (source checked 2026-09-25)

Each `JobSubmission` row is driven by one `JobWorkflow` (`job-<job_id>`) on the
hosted Temporal server. The row is the state machine: `phases.phase_of` names the
next step and the workflow runs that step as a `JobService` activity, so a
restart, a terminated workflow or a lost server resumes from the row. The
external runner handle is persisted the moment it exists, so recovery polls the
same runtime instead of launching a second one. Result ingestion is idempotent.
[Temporal orchestration](../architectures/temporal-orchestration.md) has the
workflow, dispatcher, queue and Schedule design.

```text
API insert + commit --wake--> JobDispatcherWorkflow: start job-<id>, admit
job-<id>: bind -> [wait / prepare] -> admitted -> launch -> poll -> terminalize -> finish
                                                   |                    |
                                                   +-- JobRunner -> Harbor --+
```

`JobService.admit` captures its owned, waiting job IDs under the admission lock.
The Studio and run-group passes and every claim use that set. A workflow that
marks another job ready during the pass leaves it for the next pass, so it cannot
claim without the lane and group reservations computed for it.
The ID filters bind arrays so a large waiting queue does not exhaust SQL parameters.

A run group's `max_concurrency` is checked against that group's running trials, except in a campaign: there it is checked against all of one person's capped run groups, because a range over 500 tasks launches in pieces (`run_group_concurrency.py`). A held piece needs no separate wake, since the claim tick reads every ready row.

`claim_readiness_conditions` leaves out a job pledged to a campaign that is still `filling`, so neither the Studio nor the run-group pass reserves anything for it. Its image preparation still runs. The commit that fills the campaign asks for a dispatcher pass (`okf/architectures/campaigns.md`).

When a held own-key quote expires by campaign fire, the worker can refresh it
at launch. See the [gateway ceiling checks](../architectures/platform-gateway.md)
for which siblings still count before a key is issued.

On every lane, jobs and retries of a paused run group (`run_groups.paused_at`
set, added 2026-11-03) wait while launched trials finish. If the pause lands
after claim, `_stopped_before_launch` hands the job back unlaunched and
`defer_unstarted_launch` restores its attempt. The worker checks after claim,
bundle materialisation and runner preparation. It reads cancel intent last
so a cancellation during the pause lookup still seals the job. For a team
with an execution descriptor it checks again under the job lock before
activating seats. It commits their keys immediately before submission.

A minted LiteLLM key lasts 16 days and a pause has no end. Hand-back clears
the job route's `token_id` and `judge_token_id` (STA-101). For a team agent
job it also clears `token_id` and `minted_at` on open `seat/` routes in role
order. This leaves the independent judge route alone. The next launch's
`prepare` revokes the old aliases and mints fresh keys. `resume_run_group`
clears the pause and requests dispatch on commit. Nothing polls a paused group.

The runner selects the docker, gke or gcpbatch lane through configured adapters; the AWS
Batch lane and its acquisition journal were retired on 2026-10-02
([tombstone](../architectures/aws-batch.md)) and the EC2 lane on 2026-10-05
([tombstone](../architectures/aws-ec2-lane.md)). Harbor owns task execution and grading; the worker owns durable coordination. Run-group
retries retain the original physical execution and link its replacement.

The local runner persists job configuration, a durable handle, and Harbor output
so status and collection survive a worker restart. Harbor's process environment is
an allowlist (`LocalHarborRunner._child_env`: the frozen PATH, Docker client
settings, the reviewed selectors, the saved task secrets a no-default
`[environment.env]` entry names (`task_env.environment_fills`), and on a Batch grader VM smaller than its task's
declaration the two container limits, `GE_BATCH_CONTAINER_CPUS` and
`GE_BATCH_CONTAINER_MEMORY_MB`, since 2026-11-01) and no `HOME`, so Harbor resolves `~` through the uid's passwd entry:
`/home/ge` in the hosted control-plane image (uid 65532), the user's own home on a
laptop. Its `~/.cache/harbor` is a download cache shared across jobs, as on any host;
a uid with no passwd entry would crash Harbor's import, so for one the runner sets
`HOME` to the job's own `.home` directory. The GCP Batch VM runner
materializes the phase manifest and task inputs, builds the credential/model
route specification, and invokes the same local Harbor adapter. It removes role
secrets before publishing output artifacts and a phase completion record.

Cancellation at the local submission boundary uses a runner rollback handshake.
The final process launch and rollback share one lock: rollback either fences a
pending launch before `Popen`, or returns the durable handle when launch already
won the race so the caller can terminate it. Short-lived operator commands use
the runner's daemon-backed submission awaitable because cancelling an
`asyncio.to_thread` await neither stops its worker nor lets `asyncio.run` finish
shutting down its default executor. Their rollback await is separately bounded;
the daemon reconciliation can finish after the operator event loop closes if
the launch boundary itself is blocked.

The [direct harness qualification record](../agents/qualification-2026-09-10.md)
records bounded local runs and distinguishes completed execution from passing
the task verifier. The registry binds all twelve reviewed benchmark-native names
through `custom_agents.py`; the local runner resolves those maintained import
paths through `load_custom_agent_class` in `custom_agent_loader.py` while
rejecting caller-supplied paths. The bindings travel in the ge-core
wheel each batch job ships, so a VM always runs the launching worker's registry.
Execution still runs through Harbor. Cloud and GUI acceptance remain
separate gates.

While a trial runs, `ge_core.live.publisher` publishes a live ATIF preview into
the trial's `.ge-live/` directory by tailing the agent's log. The tail,
publisher, watcher and cost estimate moved from `ge_worker` into ge-core in
ticket 414 because a batch VM runs only ge-core (installed per job since
2026-09-23; see below). Which
projector folds a harness's log into steps is one `HarnessLiveProfile` row per
runnable harness (`ge_cli_core.native_projection_registry`, in standardenvs-core since STA-1137;
`test_every_runnable_harness_has_a_live_profile` fails on a missing row) rather
than a growing if-chain: Codex reads its rollout JSONL tree with
`agent/codex.txt` (exec JSONL) as the declared fallback; goose, claude-code
(stream-json) and grok-build fold their own `agent/<name>.txt` in place, since
Harbor's goose ATIF otherwise collapses a whole run into one oversize step
(tickets 181, 414). grok-build's projector (2026-10-19) folds `thought` deltas into the next
step's reasoning. Its `end` or `error` total takes precedence over the session's
call sum. Grok's `cost_is_partial` flag rules out both the reported amount and
an estimate for that report.

For live Codex rollout and exec logs, Claude Code and Grok Build, the worker keeps
one active session and the totals of earlier sessions (STA-1951). A different ID,
an anonymous start or a decrease in any comparable anonymous counter closes
the active session. Replays within the active named session keep the higher
counters. A return to A after B starts another session. In Codex exec,
`turn.started` begins a new count even on the same thread. Two completed
turns of 100 and 20 tokens then contribute 120 tokens.

A replacement file starts a new count and inherits the last reported CLI
version. In Grok Build the old file's terminal total stays in the sum while
the new file's calls accrue. Its own terminal total replaces those calls.
In the same file, a valid `usage` record after `end` or `error` starts a fresh
sum when it names a different `sessionId`. A late call with the same ID or
no ID leaves the terminal total in place.

If the native log on the same inode shrinks below its committed offset, the tailer
starts at byte zero in the next cursor generation and retains the earlier usage as
it does on replacement. If the shrink cuts bytes held in memory and the committed
checkpoint still matches, the tailer resumes from that checkpoint. The trajectory
writer compares cursors on the same path, device and inode. It rejects an older
generation, a lower offset or event count within a generation, or a changed
checkpoint at the same offset within a generation (STA-2039).

If a Claude Code or Grok Build session reports a cost but has no token count,
the worker keeps the price and publishes a null token total. A count for that
session, including zero, can fill the gap until the next session starts.
The first count for the active named session keeps its reported price if
the update omits the price. An invalid or partial price clears the retained
amount even when the report repeats or omits the counters. Later growth
without a price or estimate also leaves the cost unknown.
If the next session starts before the count arrives, the token total stays
unknown across restarts.

Harnesses on the universal projector can write usage before the log names a
model. When a replacement file arrives, the worker holds the old file's usage
apart if it is one group with input and output counts, no model and a session
ID on its usage record. The published cost is null while that group waits. A
record that names both the same session and its model prices it. The new file's
calls are priced separately, so counts from two files never form one price.
If that model has no price, or a second replacement arrives with another
unpriced group, the cost stays unknown. Usage that does not qualify leaves the
cost unknown at the replacement, including two or more groups without a model;
each turn's usage is one group (STA-1951).

A call that names its session is priced on the model that session named, or on
the current model when no session named it, such as the one from the run's
settings. Any other named call is unpriced until a record names both its session
and its model, and a second unpriced group before that record leaves the cost
unknown. A step published before that record shows no model, and neither does a
step holding calls of two sessions on different models. The worker keeps each
named session's model, so sessions can take turns. When the saved usage state
would pass its 64 KiB size limit, the sessions whose models were named longest
ago are left out, and after a restart their calls are unpriced until a record
names their model again. A model record with no session name applies to every
session until another record names one. A call with no session name is priced on
the model named last. Partial counts of two named sessions are never paired.

A model name over 1,024 bytes, or with half of a surrogate pair, is never saved.
After a restart, calls of the session that named it are unpriced until a record
names its model again. In a published step, half of a surrogate pair becomes `?`.

The session ID comes from the `session` path on the harness's `EventShape`
(Antigravity CLI). For a harness without a row it is `session_id`, `sessionId`,
`sessionID` or `conversation_id` on the JSON object that holds the model or the
usage, or else on the nearest object around it. The other rows declare no path,
so their unpriced usage leaves the cost unknown at a replacement. A usage state
saved by a release without these session fields still restores its counts.

Before switching to a newer rollout, Codex drains the previous file in bounded
reads, including a complete last JSON record without a newline. It skips a torn
last record. If a record is malformed, the worker publishes the valid steps
and usage before it and skips the damaged suffix. With no progress to publish,
it switches immediately. An unexpected read or projector failure leaves the
published cursor on the old file for the next attempt.

The raw tailer
passes the live cost estimator to every structured projector, as the codex tailer does, and also
the configured model, which codex instead reads from its own events. The tail opens a log through `O_NOFOLLOW` directory descriptors and reads it
only as a single-link regular file that group and others cannot write (`live/native_tail.py`). It
does not require the tailer to own the file or its directories, and neither does the live read of
`verifier/reward-details.json` (`live/publisher.py`): Harbor runs the agent as a task's
`[agent] user` (the code-review tasks use `reviewer`) and chowns its logs only after the agent
exits, so before 2026-10-11 a non-root agent's preview read "native log is not a safe regular
file" until the run ended.

A task that sets `[metadata.ge] live_log` names one file in its trial's folder, and the publisher then tails
that file as raw text for every harness, codex's rollout tree included, in place of the agent's own
output (2026-12-24, [ADR-0097](../adrs/adr-0097-a-task-names-its-live-log.md)). It reads the setting
from the trial's `task.toml` at each publication (`read_task_live_log`). When `config.json` omits
`agent.name` or sets it to `null` with a structurally valid `module:Class` `agent.import_path`,
`TrialWatcher` accepts the trial only when the absolute `task.path` declares a valid
`live_log`, publishing that log as `agent_name="unknown"` without importing the module, broadcasting
`import_path`, or selecting a native file from it. The rest of the path is that
of any raw log: the same scrubbing, stream limit and move to the grader's output.

Most harness logs never echo the prompt they were started
with, so the preview used to open on the agent's first message. Since ticket 446
the watcher reads `task.path` from the trial `config.json` it already validates
and the publisher puts that task's `instruction.md` first, as `user` step 1,
unless the harness writes its own `user` step before its first `agent` step
(codex does). The decision is made once, on the first batch that has steps,
because published step ids never change; a first batch holding only `system`
steps gets the instruction. Only an absolute `task.path` is used: our runner always records one (337 of
337 run configs on the dev host), and a relative one, which an imported CLI run
carries, is relative to Harbor's working directory and would otherwise resolve
against the worker's
(`test_a_relative_task_path_is_never_resolved_against_the_workers_directory`).
The file's final component is never a link; its directory is vouched for by the
validated config. The text is capped at
256 KiB and scrubbed like every step, and it is the same text Harbor's final
document opens on, so the ids line up and the finished page shows it once
(`test_a_stream_opens_on_the_task_instruction_for_a_harness_that_never_echoes_it`,
`test_the_task_instruction_is_published_once_across_polls_and_a_restart`,
`test_a_harness_that_echoes_its_prompt_is_not_given_a_second_one`).
On the docker lane the worker's `TrialWatcher` runs the
publisher over the shared job directory. On gcpbatch the VM runs
the same watcher beside Harbor (`ge_core.live.vm.VmLivePublication`, agent
phase only, one-second tick) and `LiveRelayPush` mirrors each durable step
batch, the meta and a bounded `harbor.log` tail to `jobs/<job>/agent/live/` in
the lane's named object store (on GCP the batch bucket, whose `jobs/` is the only cloud
copy of that run data). On a fresh push's first sync, if the store
already holds a prior sequence for that trial, it writes one boundary object
first (no steps, `restart: true`) -- ticket 450, covering a retried VM that
dies before its own first step; the two-VM GCP Batch note has the detail.
On those lanes the worker does no preview work
at all (ticket 445): `_refresh_live_previews` and `_reconcile_terminal_previews`
return at once for a lane in `REMOTE_PHASE_LANES`, and the API reads the bucket
itself (`LiveRelayReader`), for the trial stream, the job's live-trial list and
the `harbor.log.tail` that `GET /jobs/{id}/logs` streams while a batch job runs.
The tail is scrubbed on the VM before it is pushed. A Cloud Storage notification of the
bucket's `jobs/` writes reaches the worker's event consumer (`batch_events.RELAY_EVENTS`,
`GE_WORKER_RELAY_EVENTS_SUBSCRIPTION`), which reads only each message's `objectId` attribute,
drops every object that is not a live-relay object before any database work, and in the commit that
precedes its ack sends `live_relay:<job>:<trial>` on `ge_worker_queues` for a trial's object, or on
`ge_live_changes` `job:<job>` for the job's `trials.json` and `job_log:<job>` for its `harbor.log.tail`. The same
consumer reads gateway call-record notices (`batch_events.GATEWAY_CALL_EVENTS`,
`GE_WORKER_GATEWAY_CALLS_SUBSCRIPTION`, 2026-11-10) and adds a `gateway_call_records` row
from the notice's metadata and size for each eligible object (including optional `se_key_prefix`, `trace_id`,
`traceparent`, `error_code`, `first_token_at`, `ended_at`, `cache_read_tokens` and
`cache_write_tokens`, stored as NULL on pre-rollout notices lacking them), and in the same commit
stamps `se_key_access.minted_at` for unconfirmed SE keys in the batch with one `minted_at IS NULL`-guarded
`UPDATE` (no extra reads, zero rows updated for already-confirmed keys), before its
ack; it never reads the object, and a redelivered notice adds nothing. Tombstoned owners
and records through a requested deletion cutoff are excluded. A notice without a usable creation
time is indexed without one and queues backfill, including under a deletion cutoff. A notice past the
retention cutoff is indexed and queues its expiry in the same transaction. The days come from
`ge_worker/call_record_retention.json`, which the bucket's lifecycle rule also reads (no environment variable sets them). A post-commit check requeues a deletion that raced the insert; the existing local
reconcile recovers tombstoned owners missing a request or retaining index rows and queues expired indexed records by object creation time, without scanning the bucket.
The consumer writes each SE row with its run's id and, in the same transaction, adds the rows it
inserted to their runs in `gateway_key_runs`. A call with no session is a run of its own.
Deletion and expiry subtract only the counted rows they delete, and no new wake or recurring task
is needed.
The separate call-record consumer shares the gateway wake but never delays key revocation; legacy
NULL timestamps are backfilled once from exact-name object listings with failure-only retries. The storage
worker keeps failed requests pending ([platform gateway](../architectures/platform-gateway.md)).
That stamp is
<!-- Review finding declined (PR 3039 r4): dated notes are this bundle's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->
`batch_events.confirm_se_keys`, which the one-shot `ge_worker.call_record_backfill` (2026-11-30)
also calls after it fills a row's NULL columns from its object; that backfill is run by hand,
never by the worker loop ([platform gateway](../architectures/platform-gateway.md), "Backfill").
Run it once the new worker has replaced its predecessor and the jobs in flight when the new
callback rolled out have finished. Which SE rows it then counts into their runs is stated once in
[platform gateway](../architectures/platform-gateway.md), "SE-key run summaries". The worker's
relay pull, its rotation cursor and the stash around `_materialise` are deleted
(`test_a_batch_lane_job_gets_no_preview_work_from_the_worker`, deleted in STA-107). After the
terminal ack, `_discard_run_output` does nothing for a batch job: ingest reads the
shipped manifests through the bucket and extracts nothing, so a remote lane keeps
nothing on the worker host and the bucket is the record
(`test_a_batch_jobs_ingest_writes_nothing_to_disk`, deleted in STA-107). At the end of `finish`, the
workflow's last step and after its route release and retry commits (2026-10-17),
`_save_trial_copies` saves each finished harbor-run trial's trace-metric projection
through `save_trial_metrics` and its trial records through `save_trial_records` in one
session, reading the shipped output as the API does; a failure is logged, never holds
the ack or cleanup, and leaves the first Analyze view or Task QA read to use the files.
`job_finish` runs under the long step timeout, so its heartbeat, not a ten-minute limit,
ends an attempt; a retry skips trials already current and restarts the one in progress.
A local lane's
`_ship_local_output` (ticket 457) uploads `LocalHarborRunner.job_dir`,
`<work_dir>/<job>` (`jobs/<job>` beside `harbor.log`, laid out like a batch phase
tree so the same readers serve it), to `default_storage` through
`put_run_tree` (since 2026-10-28 a link to a file in its own trial, or outside any trial to a
file in the folder, ships as that file, any other link or special file is left out and listed in `unshipped-paths.json`; before, one link
failed the upload and kept the folder) and, once `exists(digest)` confirms it, records one
`job_provider_phases` row (`LOCAL_SHIP_PHASE`, provider = the job's lane)
(`test_a_finished_docker_job_records_a_provider_phase_row_with_its_digest` (deleted in STA-107), which
now also asserts the folder is gone). Once that row is committed,
`_remove_shipped_local_output` removes the folder off the event loop, but only
while the durable row still names the digest just verified (a later ship's
differing digest keeps it); a removal failure logs and the next terminalization
pass retries it. A regrade of a local-lane trial reads only the shipped tree
(2026-10-15): `prepare_grading_retry` (`jobs.py`) rebuilds just that trial
from the bucket into `regrade-sources/<job>-shipped` (`materialise_dir`, selected
by `trial_subtree`; `_discard_grading_retry_wrapper` removes that tree with the
wrapper at the terminal ack) and rehashes it with `bounded_tree_digest`, refusing
the launch if it drifts from `source_evidence_digest`. A folder still on disk is
never read, and a source with no shipped tree is the same `grading retry source
outputs are unavailable` refusal as a source with no output at all. `ship_run_folder` (`run_outputs.py`)
is the one writer, used by the worker and the backfill. It acts only when
`output_dir` is `<job_dir>/jobs/<job_id>`
(`local_run_folder`), absolute and with `<job_dir>` itself named for the job: a CLI
import's `output_dir` is a snapshot under
`bundles/trial-artifacts`, whose grandparent is the whole bundle store
(`test_a_docker_job_outside_a_run_folder_is_neither_shipped_nor_removed`, deleted in STA-107). It
refuses a folder that still holds `secrets/`, a `.secrets.orphan-*`, or `evidence/`
(its `.harbor-state-*/hmac.key` can forge the END contract), all of which
`discard_secrets` removes and an interrupted cleanup leaves (`holds_credential_material`,
`test_a_run_folder_still_holding_credentials_is_never_uploaded`, deleted in STA-107). An unconfirmed
or failing upload records nothing and does not fail the job
(`test_a_docker_upload_keeps_its_folder_until_exists_confirms_it` (deleted in STA-107),
`test_a_docker_upload_failure_keeps_the_folder_and_the_job_still_succeeds`, deleted in STA-107). Both
cancellation acks ship too (`test_a_cancelled_docker_job_ships_its_run_folder`, deleted in STA-107).
`LOCAL_SHIP_LANES` is `WORKER_LOCAL_ENVIRONMENTS` (the lanes with host queue scope
in `ge_core/lanes.py`: docker and gke, each a `LocalHarborRunner`), now defined once in `run_outputs.py`. For those lanes
`lane_output_storage_for` lends the application's own storage without its `close`
(`_Lent`), never the batch handle `phase_storage` parses and never a fresh
`GcsStorage`, whose constructor validates the bucket, so `job_output_reference` and the
run-folder routes read the shipped tree on a host that does not hold the folder.
`ge-ingest docker-output-backfill` uploads finished local-lane jobs that have a run
folder here and no recorded digest, and never deletes. It commits one job at a time
and rolls back a job whose row cannot be committed, then goes on. `--limit` counts
uploads and failures, not rows: a shipped job is not a candidate and a row this host
cannot ship (a CLI import, another worker's job) does not use the limit up. A dry run
reports a folder holding credential material as a failure, as the real run would.
`--remove-shipped` switches the same command to
`remove_shipped_docker_run_outputs`: for each job whose row already carries a
digest, it removes the folder once `exists(digest)` re-confirms the upload and
reports bytes freed per job and in total; `--dry-run` reports what it would free
and frees nothing; a job with no row, no folder, or a digest this bucket does not
hold is skipped. No worker extracts batch phase trees since SN-U11, so
`scripts/prune_batch_run_trees.py` is deleted; trees an older build left on the data disk
go with that disk (SN-U15). `.ge-live/meta.json`
carries `live_tier` so the console can say whether the steps are parsed or a
text floor.

### Bundle cache and admission reads (2026-09-29)

A held job's post-publish remap reads its task's admission files through the
manifest (`admission_view`), not a bundle copy. After preparing a job on a local
lane, and again when a local job finishes, the worker calls `_bound_bundle_cache`,
which sweeps at most once per `_BUNDLE_SWEEP_SECONDS` (60 s) since each sweep walks
the whole cache; a call inside the interval schedules one sweep for when it ends,
so an idle worker still evicts what a burst left. Bundle directories under
`bundle_root` beyond `bundle_cache_max_bytes` or `bundle_cache_max_files` are
removed least recently used first, and never one a pending or running job's
`harbor_job_config` names, a skill overlay in its agents' `skills` or its frozen
`skill_overlay` record included (a regrade keeps only the record; 2026-10-08).
The claim path's `prepare_task_job` materialises those overlays beside the bundles. `evict_bundles` renames a directory aside before
deleting it and puts it back when a launch reused it after the scan; a hit that
finds its directory gone rebuilds it. A filesystem error is logged and the launch goes on.

At launch, the worker checks verifier approval against the actual task inputs. For a
managed archive on Docker or GKE, each launch rebuilds a private copy from verified
storage and gives Harbor the directory that passed admission. The worker removes this
attempt's copy if launch stops before handoff, or if submit fails and the runner proves
the runtime is inactive. A cancelled claim waits for local setup to settle. If submit
failed, it waits for the runtime check and the cleanup that follows proof of inactivity.
A successful submit or uncertain liveness keeps the copy for terminal cleanup. Writes
in one attempt cannot alter the next attempt's copy.
Batch checks the pinned archive's bounded admission view at claim and before creating
a new phase, after runner image and capacity holds clear. These checks cover retries,
regrades and runs released from holds. A Compose
refusal is nonretryable
and records `environment_configuration` at claim and after Batch confirms cancellation
of a refused phase. For a verifier approval
refusal, get the exact committed version accepted, record owner trust for it, or
remove the named Compose setting.

## Start and inspect

Use the [isolated development stack runbook](isolated-worktree-dev-stack.md)
for environment, database, and port selection before starting services. The worker
entrypoint reads settings from the environment, not `--concurrency` or
`--log-level` command-line flags. With the dev-header backend, set
`GE_ENVIRONMENT_NAME=local` in the checkout's `.env` or use `mise run worker`.

```bash
uv run python -m ge_worker.main
```

It serves the task queues in `GE_WORKER_SERVES` (default all six: `ge-runs.<deployment>`,
`ge-runs-local-<id>` named by `<runner_work_dir>/.host-queue-id`, `ge-runs-control.<deployment>`,
`ge-repo-imports.<deployment>`, `ge-scores.<deployment>`, `ge-finish.<deployment>`; the hosted VM's
`worker` serves `["shared","control","imports"]`, so it makes no marker and no work dir, its
`score-worker` serves `["scores"]` and builds no runner services, and its `finish-worker` serves
`["finish"]`, which runs only `job_terminalize`, and at its start the two re-read passes below). Each scope is its own Temporal worker with its own activity slots: repository imports run
on the `imports` worker, capped at `GE_WORKER_MAX_CONCURRENT_IMPORTS` (default 100, raised as imports grow),
so they never take the control worker's slots (TM-29). Settings refuse an import queue that equals the run, control, host or dataset queue, before and after the deployment suffix. The control worker still registers the import
workflow, so an import started there before the split finishes. All of it runs on `GE_TEMPORAL__ENDPOINT` and
namespace, and on the control queue it starts the one `reconcile.<deployment>` workflow (or hands the
running one the current registry) and deletes the per-row Schedules (`schedules.housekeeping` is the registry it runs; the list is in temporal-orchestration.md) and starts the dispatcher. Harness releases refresh at control-worker startup, on an admin card refresh, and on an admitted unknown pick. Since
2026-11-27 no row records completed rounds: a commit that marks a dataset asks the control
queue's `RoundRegistryWorkflow`, which the control worker serves (temporal-orchestration.md,
Round registry). The API
starts each repository import's `RepoImportWorkflow` on the import queue, which reads the import's
task folders one activity each (`okf/architectures/repo-imports.md`); the control worker only
finishes imports started on the control queue before the split. Before polling any queue it checks schema currency and
verifier image parity, and takes an instance lock on the host queue when it serves one. Importing
`ge_worker` first defaults `GRPC_VERBOSITY` to ERROR (`ge_core.grpc_logging`), so the
gRPC C core's info lines, such as fork_posix on each subprocess, stay out of the log. The control
lease's own connection goes through `ge_api.db.cloud_sql.connect_one`, so with
`GE_API_CLOUD_SQL_INSTANCE` set it opens Cloud SQL in-process like the engine.

Pass `launch_admission=` to `ge_worker.main.main`, `run` or `serve` to use the
[same admission policy as the API](../adrs/adr-0062-public-core-private-hosted-boundary.md).
The worker binds it before selecting queues so background launches inherit it.

Pass `compute_accounting=` to the same functions to bind the deployment's
[`ComputeAccounting` policy](../architectures/compute-usage-metering.md) (STA-1049).
The worker binds it alongside admission before selecting queues, so launches,
closes and child tasks inherit it; with nothing bound, attempts and closes are
recorded with no rates, estimate or charge (STA-1061 slice 1.6).

Pass `transfer_accounting=` to `main`, `run` or `serve` to bind a transfer
writer for the worker and its child tasks. Omitting it records each event's bytes
with no price, even when a compute policy is bound.

To add handlers, pass `factory=` to `ge_worker.main.main`, `run` or `serve`.
The factory takes a `WorkerContext` and returns an async context manager that
yields a `WorkerRegistration` (both in `ge_worker.registration`). It opens once
per startup before the Temporal workers start. Borrow the worker settings,
session factory, Temporal client and services from that context. A scores-only
process supplies `None` for services. Close resources the factory creates when its
context exits, after the Temporal workers drain and before the job service closes.

Key `queues` by scope name. A process serving `control` also starts each named
`startup` callback once and passes the stop event to each named `consumers`
callback. Consumers must wait for that event before returning. An early exit
stops the worker. A registered startup pass may finish normally. An uncaught
exception or cancellation before shutdown stops the worker, as it does for
the built-in passes started by `start_pass`. Score projection keeps its own
retry through `retry_beside`. Shutdown cancels unfinished startup passes and waits for
consumers alongside the Temporal drain. A fail-fast signal also cancels the
registered consumers. Put ordered recovery callbacks in `recovery` to share the
[deployment reconcile](../architectures/temporal-orchestration.md#task-queues).
Set `identity_startup` to run identity passes at the control worker's start, and
`identity_recovery` to run identity steps in the deployment reconcile (STA-1056). There is
no built-in one of either since STA-1061 slice 1.15, so leaving them unset runs none.
Set `invitation_expiries` to run an invitation expiry consumer on `control` (STA-1057);
there is no built-in one since STA-1061 slice 1.12, so leaving it unset runs none.
Set `usage_delivery_consumers` and `usage_delivery_recovery` to run a usage delivery
consumer and its reconcile wake on `control`; there is no built-in one since STA-1061
slice 1.5, so leaving them unset runs neither.
Set `compute_usage_stored` to run a stored compute usage consumer on `control`; there is no
built-in one since STA-1061 slice 1.8, so leaving it unset runs none. A build that shares the
Cloud SQL database registers it only where `GE_WORKER_USAGE_CLOSE_ENABLED` is on.

A build that delivers usage registers one consumer, which the control worker starts under
that lease and which needs the [Stripe meter key and name](main-vm.md#2-fill-the-secrets).

**Check the vault before starting a worker on a restored database.** When a control worker starts
anywhere but `GE_ENVIRONMENT_NAME=local`, it deletes every secret in its vault that its own database
does not name (STA-576, 2026-12-07). A restored database does not name the secrets saved after its
backup. If the live database uses the same vault, its secrets go too, and the vault bucket keeps no old
versions or soft-deleted objects to bring them back. Run `ge-ingest credentials gc --dry-run` first,
with that worker's settings: it lists what the start would delete and deletes nothing.

The control worker runs the CLI listing consumer where
`GE_CLI_MODEL_LISTING_ENABLED` is on (the main VM), or for its own isolated
loopback `ge_test_dev_<user>` database. It runs
`GE_WORKER_CLI_MODEL_LISTING_CONCURRENCY` (2) independent lanes, each subscribing to
the private `ge_worker_queues` channel before reading durable requests, draining at
startup and listener reconnect, and claiming one request at a time through the
existing writer, so one user's long group holds only its own lane (2026-11-18).
Beside its drains it runs one
start pass (`request_stale_listings`, 2026-11-17). The pass reads the version each baked
CLI reports and queues every model-list group with a live sign-in and no try at that
version (an entry there, or a kept list whose `checked_version` names it).
For public-catalog providers (OpenRouter), the pass also requests already-tried
keys unless a request is pending or a try has completed since this startup.
The start pass takes one database clock timestamp and reuses it across retries.
A claim uses a fresh direct gateway instance for the key's account list,
not the shared public list.
A group refusal counts as a try only if it covers every live sign-in, so startup
queues a group whose migrated refusal left a live sign-in untried.
A failed start pass retries from one second, doubling with no ceiling,
and no drain waits on it; a baked CLI that reports no version fails the pass once the
other CLIs' groups are queued (2026-11-18). Committed inserts, deletions
and `requested` changes wake it, including credential registration and replacement,
Refresh models, claims and results.
An empty queue holds no database session or timer. Pending leases wake at their
earliest actual expiry; database failures and row contention back off from one second,
doubling with no ceiling, until a notice ends the wait; no registry row wakes it (the
`cli-listing-asks` row went with PR 35a, 2026-11-17). Claims keep
ten-minute leases, two attempts and existing credential
refresh and write fences. Startup removes the retired `cli-model-listing`
Schedule; its activity method remains for old workflow histories. No stored-model
TTL scan is added; the dispatcher's full-pass timer is gone (it waits for a wake or a stored deadline).
CLI queue integration checks observe the committed notice and real claim before
releasing the writer. An existing-row request test drains earlier notices through
a committed marker before checking the request update's notice and claim. One
ten-second test deadline stays below the retired
30-second cadence without imposing a subsecond CLI completion requirement.

The control worker also runs the run group summary consumer (`run_group_summaries`,
`okf/architectures/run-submission.md`), started beside display preparation and CLI
listing and watched by the same fail-fast `consumers` list. It subscribes to
`queue:run-group-summaries` on the live channel, and at its first pass asks once for every
group with no stored row or a row of an older shape and, in the same commit, makes every
group's stored keys the calculated ones (`run_group_keys`, 2026-11-29; one statement that
writes only rows that differ). It then writes the `run_group_activity` row of each custom
benchmark group that has a summary and no such row, one commit per group (2026-12-30).
It drains at startup and on reconnect.
An empty queue holds no session or timer; after a pass that did work it rests 5 seconds,
and after a failed group it rests one to 30 seconds, doubling, with new asks waiting
for either rest.

Beside it the control worker runs the compute usage consumer that a build registers as
`compute_usage_stored` (`okf/architectures/compute-usage-metering.md`) in the same `consumers`
list; this repository has none. It subscribes to `queue:compute-usage`, asks at its first pass for every attempt and
month with no stored row or one of an older version, including the owner-only month views,
and drains at startup, on reconnect
and on each notice. It has no rest after work: an empty queue holds no session or timer,
and only a failed pass waits, from one second doubling with no ceiling (Code rule 12),
cut short by a new notice; a pass that finds another worker holding its rewrite lock counts as
failed, so a holder that exits before its commit strands no ask. No registry row wakes it
(the `compute-usage-asks` row went with PR 35a, 2026-11-17): after an outage the next try can be as far off as the outage was long,
and the next ask on the books ends the wait at once.

The control worker also runs the stored run row consumer (`run_list_rows`,
`okf/architectures/run-submission.md` "Stored run rows") beside it, in the same `consumers`
list. It subscribes to `queue:run-list` and at its first pass asks once for every listed run
with no stored row or a row of another shape. In that ask's commit and under the pass's
rewrite lock it makes every trial's stored keys the rule's (`trial_keys`, 2026-11-29;
`store_trial_keys`, one statement that writes only rows that differ), so a start whose key
write fails commits no ask, and each pass does the same for the trials of the runs it stores.
The same start commit makes every stored Analyze board's keys the rule's (`store_board_keys`,
2026-11-30), and a pass does so for each board covering a trial whose keys it changed.
Each of those writes also makes the boards' stored leaderboard page keys the calculated
ones (`analyze_page_keys`, 2026-11-30, STA-74), and the start commit does so for a stored
page whose board holds no part.
That ask and every pass, one with no asks too,
record the build in `run_list_state` once no listed run is stale (`record_built_shape`), and
REST's run lists check it before they read the rows. After a pass it waits for the next ask, and asks
that arrive during a pass start one more at once; a pass with a failed run rests one to 30
seconds, doubling. It and the run group summary consumer run the same loop, `serve_asks` in
`services/ask_consumer.py`, each passing its own subject, start ask, pass and gap.

The control worker also runs the campaign follow consumer (`campaign_follows`,
`okf/architectures/campaigns.md`, added 2026-11-24) in the same `consumers` list, on the same
`serve_asks` loop. It subscribes to `queue:campaign-follows`, which each insert into
`campaign_follow_asks` sends, and it asks for nothing at its first pass, since every ask is
already a stored row. Before reading eligibility and locking campaign tiles, the consumer
locks the ask's task families and the parent and fork families reached by those jobs and returns.
It drains at startup, on reconnect and on each notice, finishing each ask in its own commit.
It has no rest after work, and a pass with a failed ask rests one to 30 seconds, doubling,
keeping that ask. The same lifecycle runs a separate campaign comparison queue on
`queue:campaign-comparisons`, which comparison marks send. It seeds missing readable
snapshots at startup and drains pending generations at startup, reconnect and each notice.
Each queue waits on its own event and has its own failure backoff, so a comparison build
does not hold up a follow or publication ask. A shared worker starts neither queue.

It runs the comparison ask consumer (`comparison_asks`, `okf/architectures/live-events.md`,
added 2026-11-24) the same way, subscribed to `queue:comparison-asks`, which each insert into
`comparison_asks` sends. A comparison's asks are finished together in one commit under a key share on the
comparison's run groups and the score locks of its task families, so a score drain of one of
its jobs waits for the measure instead of overlapping it. A shared worker does not start it, and a consumer that exits stops the worker.

It runs the page key ask consumer (`page_key_asks` in `services/board_keys.py`, added 2026-11-30,
STA-74) the same way, subscribed to `queue:analyze-page-keys`, which each insert into
`analyze_page_key_asks` sends. A page key drop that takes no lock stores an ask naming a board, a
benchmark or a task, and a change to an account's stored list (`users.permissions`) stores one
naming the account (`okf/architectures/zero-display-sync.md`, Stored page keys). A pass reads every
ask, takes the board key lock, lists the boards those asks cover, makes their stored page keys the
calculated ones, keys each asked account's own boards and pages again
(`store_account_board_keys`) and deletes the asks it read, in one commit, and a pass that fails
keeps them for the next. Its start writes no ask,
because the start commit above keys every stored page. A shared worker does not start it, and a
consumer that exits stops the worker.

On the same wake, the control worker computes and stores public and authorized
Run scores grants independently of page keys and Analyze. Zero delivers both
kinds. The web client falls back to REST when it has neither a usable public
answer nor a usable authorized one.

At startup the worker skips deleting benchmarks and pages with a public
grant. It requests stored pages lacking authorized grants and directly
shared pages lacking a priority 3 grant. It preserves pending requests.
A failed benchmark keeps its request for retry
while the worker continues with the others. Check `public rounds ask failed`
for its benchmark ID and [ADR-0126](../adrs/adr-0126-public-custom-benchmark-rounds.md)
for the conditions that leave a benchmark without a grant.

The control worker also serves ordinary Standard and Model leaderboard page
grants on that wake. It seeds missing grants at startup while preserving
waiting asks and skipping deleting benchmarks. Denied pages retain their
input watches. See [ADR-0129](../adrs/adr-0129-reader-page-grants.md) for the
admission rule and `reader page grants queue unavailable` for a failed pass.

It runs the reader change ask consumer (`reader_change_asks` in `services/reader_changes.py`,
added 2026-12-16, STA-878c) the same way, subscribed to `queue:reader-changes`, which each
capture trigger's ask sends. A pass reads every ask, inserts a debt row for each benchmark the
ask can move, deletes exactly the asks it read and asks those benchmarks' rebuilds, in one
commit, and a pass that fails keeps them for the next. Its start writes no ask: each waiting ask
and debt is already a row, and the rebuild start pass (`ask_owed_rebuilds`) starts every
benchmark that owes debt. A shared worker does not start it, and a consumer that exits stops the
worker.

The control worker also serves `queue:campaign-expiry` in the same `consumers` list.
Its first pass, reconnect and committed notices read due campaign reservations and
claim generations. It waits until the earliest remaining deadline or the next notice.
Each changed campaign commits separately. For live campaigns, the commit includes any
eligible outside scores for the reopened tiles. The compatibility sweep calls the same
expiry operations and defers firing and completion to its recount after carry repairs.
A shared worker leaves this consumer to the control worker.

The control worker serves `queue:credential-display` in the same `consumers` list.
On startup, reconnect or a committed notice, it repairs due credential display rows
and queries the earliest stored deadline. On startup it also repairs health that
disagrees with the current support and refresh registries. With no deadline, it
waits for a notice or shutdown. Shutdown cancels a blocked database operation and
the next start recovers its uncommitted deadline. The
[vaulting note](../architectures/oidc-byok-vaulting.md) describes which writes
change the stored display.

A job held on an image publish has `wait_reason='image_publish'` and sits in
the PREPARE phase. Each look (`job_prepare_wait`) reads the
dataset's images workflow (`images_workflow_id(<org>)` of the task or draft,
its latest run). While the publish runs, the activity records it as `building` in
`preparation_builds` and the workflow waits on `wake` with no due time, until the build's
awaiter releases every row waiting on it. A Temporal outage during that look still sets a
due time of `retry_backoff_seconds`. The pre-timerless `job_prepare`, `job_prepare_once` and
`job_poll` activities (looks and sleeps inside the activity) were deleted once no execution
that used them was open.
A finished publish remaps the job's images, and the job then waits for capacity; when
that publish began before the job was submitted and an image is still unmapped, it is
started again under the same ceiling. A failed publish fails the job with the activity's
own cause, unless that cause is
retryable (`CONNECTIVITY_ERRORS`, ticket 458) or the run closed before the job was
submitted, so it judged other images; then the publish is started again
and the job keeps waiting, bounded by the 45-minute ceiling from submit
(`IMAGE_PUBLISH_WAIT_CEILING`). The ceiling only bounds a publish still running
or being restarted (472). A Temporal outage leaves the job waiting with the
error in `last_error` and looks again after `retry_backoff_seconds`. The cause is scrubbed and cut to 1000 characters. A
deferred registry probe (`wait_reason='sandbox_preflight'`, 427) resolves in the
same step, for a launch and for every retry or regrade that carries images.
`temporal workflow describe -w job-<job_id>` shows the step a job is on.
The local ingestion CLI exposes `ge-ingest job-submit`; consult its `--help`
for current submission arguments. The web run detail links an exact job using
`/tasks/<task-id>?job=<job-id>` and exposes retained evidence and failure stage.

## Run-group placement waves (ticket 180)

A run group's shared placement decision advances in waves rather than
requiring one candidate region to fit every sibling. `group_eligible_candidates`
(`ge_core.gcp_batch.placement`) reports, per candidate, how many VMs fit now
under the tighter of the project-wide `CPUS_ALL_REGIONS` cap and the
candidate's own regional headroom; `PlacementDecisionObserver._decide`
(`ge_worker.placement_observer`) persists that as `quota_paced` on the
decision and logs once per state change, not once per poll. A wave
smaller than the group is normal, not a stall; a wave of zero waits quietly
until headroom frees up. Each sibling submits the decision's machine type, marked
`placement_machine_type` so the runner treats it as the group's choice: a sibling
whose task declares more CPUs or memory still gets a bigger type of that family, and
since 2026-11-01 one running a single trial that needs less gets a smaller one
(`two-vm-gcp-batch.md`). The worker also stamps a gcpbatch launch with its grader's
measured peak (`grader_peak`, from `ge_worker.metering.measured_grader_peak`) for
the runner to size the grader from, and since 2026-12-03 (STA-170) with its task's
largest agent-phase disk peak (`agent_disk_peak_gib`, from `measured_agent_disk`),
which sets the agent's boot disk floor. A run-group child with a kept need is stamped
instead with that need's disk (`kept_boot_disk_gb`, from `job_launch_needs.boot_disk_gb`)
and launches on it, so the disk its group's fit counted is the disk it gets, even after a
sibling raised the task's peak. Both read only the runs of the job's own
account (`submitted_by`, the account the launch is metered to), so one account's runs
never resize another's.

For [hosted team sizing](../architectures/two-vm-gcp-batch.md#hosted-team-sizing),
`launch_needs.launch_spec` accepts the same explicit operator descriptor
at preflight and launch. A team launched since
[ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md) carries none
and is sized as an ordinary job.
With that descriptor, one trial contributes one VM. Its kept need uses the
sized CPU host as its floor, even when that host matches the configured type.
Quota fit and the Batch shape calculation both use `launched_on` to fit that
host to a group decision. The disk travels with the need.

Since 2026-11-16 (#1898) that fit prices each sibling at its own launch. The
runner's `launch_need(spec)` runs `submit`'s own shape rule and returns a
`LaunchNeed`: the agent phase's vCPUs and MiB, its sizing flags, and the boot disk
`submit` derives from the task's images and declared storage. Each run-group child
derives its own need once, in its own ADMIT step (`mark_waiting`, through
`_keep_launch_need`), after its images bind: one short read of its row (its
`environment_kwargs` and `harbor_job_config`, stamped with its task's agent disk peak
as its launch is) is committed before the runner reads
its task files and image sizes, so no transaction is open during those reads, and the
need is then kept with a plain `INSERT ... ON CONFLICT (job_id) DO NOTHING` into
`job_launch_needs` (one row per child job). The row keeps the need per trial and the
job's trial count (`trials`, tasks x agents x attempts, which no stamp changes), not
the trials per VM (`at_once`): a claim's lane reservation (`reserve_lanes`) can still
lower the job's `n_concurrent_trials` stamp after ADMIT, so each pick reads that stamp
in the same query and applies the runner's `at_once(trials, stamp)` to it. A pick
reads only the kept needs, in one query (`run_group_launch_needs`) that groups
the siblings by kept need and current stamp (`GROUP BY`, `count(DISTINCT job_id)` a
row) and returns the siblings with no need kept as one more row, whatever their
stamps. It returns one row per distinct shape however many siblings share it, and the
fit walks each shape with its sibling count (`needs` is a `Mapping[LaunchNeed, int]`),
so a pick's work grows with the shapes, not the siblings. Within one eligibility or
binding decision, the fit reuses each exact need and candidate-type calculation;
nothing is cached between decisions. The seed runs it in the claim's session, the
observer's re-pick in a short session of its own. Neither derives a need, so a pick
over any number of siblings
reads no task files. Once a child launches, its launch
records the group's type it launched on (`placement_machine_type`) in the row's
`submitted_on` column, in a short session of its own, with a conditional `UPDATE` that
writes only a changed value. When that note is missing (its write failed, or a worker
without the note launched the child), the pick reads the launch from the child's
handle instead. A second plain query (`run_group_unnoted_launches`) lists the
counted siblings that launched (`external_ref` set) whose kept need names no floor and no
`submitted_on`, usually none, one row per sibling however many slots (one per target
and sample) it holds, and the runner's `handle_launch_type` reads each one's
`runner_handles` row. Both queries and the need writes (`record_launch_needs`,
`record_submitted_on`) live in `ge_worker/launch_needs.py`, which `store` re-exports.
A child its task did not resize counts as launched on the
handle's type (its `submitted_on`); a resized one counts with the handle's type as its
floor. That fits it as its follow does, except on a family holding nothing as large
as that type, where it counts as unplaceable there rather than at the candidate type.
An unreadable handle leaves the sibling on its kept need. At each candidate type a sibling
counts as `machine_types.launched_on(need, type)`, the one rule the runner's own
`submit` and group follow use, on its own disk. A sibling naming no CPU type is sized
on the candidate type (`launch_type`, the type its task sizes up to in that family).
A sibling naming one keeps that type as `LaunchNeed.floor` (stored in the `floor`
column): its need is sized on the named type and the result fitted to the candidate
type (`fit_to`), as its group follow fits it. A sibling that launched on a type and
resized there follows the group by fitting its own derived type (the runner's
`_SizedSiblingObserver`), so it counts as `fit_to(candidate, derived)` rather than its
need sized anew; one that launched on the group's type unresized follows each type the
group settles on unchanged, so it counts as the candidate type. A GPU shape keeps its
size. Since 2026-11-19 (#2129) a sibling of the other kind of shape than the candidate
counts on its own type: a GPU sibling of a CPU candidate, or a CPU sibling of a GPU one.
The runner's follow keeps it there (`_SizedSiblingObserver`), so it draws its own quota
rows: the GPU row and `GPUS_ALL_REGIONS` for a GPU sibling, the CPU family row and
`CPUS_ALL_REGIONS` for a CPU one. That type starts from `LaunchNeed.own_type`, stored in
the `own_type` column by the same ADMIT step: the first shape a GPU agent asks for, else
the CPU base (the type the job names, or the configured one), sized as on any candidate
type. A GPU sibling also keeps the GPU types its request allows, in order, in
`own_gpu_types`. One that names no shape counts on the first host `gpu_shapes` finds
for those types at the CPU group's vCPUs, as `phase_shapes` does at submit, so an `L4`,
`T4` pair on a 32-vCPU group counts as the T4 host. When no allowed type has a host that
size (for a need kept before `own_gpu_types`, its stored type) it counts at its stored
shape, so its GPU row and zone offer are still checked and `hosting` keeps the
candidate. A need does not say whether its sibling is already submitted, and a dropped
quota check is silent where a refused `submit` is loud, so it is counted, never left out.
A named shape (kept as the need's `floor`) and a launch already on a GPU shape stay as
they are. A CPU sibling that launched in a CPU group keeps that group's family
(`submitted_on`, or the resized handle's type recorded as `floor`). A need kept before
the columns, and a regrade child, which launches no agent, have neither `own_type` nor
`own_gpu_types`; both count at the candidate's type as before. The project-wide check
that runs before the per-region one now fits every sibling, so a spent
`CPUS_ALL_REGIONS` or `GPUS_ALL_REGIONS` refuses a group only when no sibling fits.
Left out: a GPU sibling against a GPU candidate of another shape counts at the
candidate, only a GPU sibling's first shape is priced, and a GPU grader is not. An
unnamed GPU sibling already submitted follows the group by candidate and keeps its
stored shape, but the count still sizes it to the group's vCPUs; recording that on the
need waits for a case where it matters. A GPU-led group is fitted on the GPU-shapes
settings (`phase_placement`), so the pick and the verdict also take the real ones
(`cpu_settings`). An unnamed CPU sibling the runner places by the candidate's own
`machine_types` list (not named, not sized past the configured type) counts per
candidate at that list's first type as it is, never sized down to its declared vCPUs and
memory (the runner launches that type unchanged), so its CPU row and zone offer are that
type's, not the configured one's (#2326). A launched one counts so too while its note is
the group's GPU shape, which the worker stores when the GPU sibling seeded the group's
decision; a CPU type in the note (a CPU sibling seeded it, or a lost note was read back
from the handle) is the type it launched on and keeps it. The runner walks the list
past a refused first type, so a sibling that falls to a later one still counts at the
first, and a zone offering only a later type is refused. `hosting` and `placeable`
still judge it at the configured type.
The zone offer check below reads the same launch types, so a zone must also offer each
such sibling's own type.

Before any count, both the pick (`group_eligible_candidates`) and the waiting
verdict (`binding_metric`) keep each candidate's try list to the types that hold every
sibling some configured type holds (`machine_types.hosting`, through `_group_shapes`):
a family that can never launch one of them is not eligible, even with more room, since
that sibling's `submit` would refuse it for good. The group then waits for a family
that launches all of them, and the verdict names that family's row. A sibling no
configured type holds does not count against any family. When no one type holds every
sibling that some type holds, every type stays in and a sibling no type of the
candidate's family holds is left out of that type's count, so a family that holds no
sibling is not eligible there and binds no metric; when no candidate type holds any
sibling, every sibling counts at the candidate type instead (`placeable`), so the group
is placed and each `submit` refuses its task with the reason rather than the group
waiting. Siblings are grouped by type and disk and walked
smallest first: each group takes as many VMs as every row's remaining headroom holds,
a group that fits none is passed over, and the wave is the total taken. The first row
to refuse a VM is the binding metric, and a candidate is at zero only when no sibling
fits on its own. A sibling with no kept need counts at the group's type and the
deciding job's disk: on a re-pick the disk the deciding job's handle names
(`handle_boot_disk`, its `runner_handles` row), on the seed the seeding job's kept
`boot_disk_gb`, else that job's `disk_gb` or the 50 GB default. A seeding job whose own
need was not read therefore folds them at the requested disk; measuring that fallback
remains a follow-up (#2153). That covers one
not admitted yet (still waiting on image publication, `wait_reason` `image_publish`,
or admitted before needs were kept), one whose shape the runner refuses (its `submit`
then fails it), one whose derivation raised (logged; its admission still goes on to
wait for capacity), and one whose derivation fell back to a default. A task file
missing from its bundle or not parsing, an image size the registry did not answer
(the read raised, or `compressed_bytes_for` returned None after a timeout or a
non-200), or no task store to read from gives `launch_need` no need to keep, though
`submit` still launches the default.
The seed prices every sibling at the seeding job's derived disk (`launch_boot_disk`)
and the re-pick every sibling at the deciding job's handle disk (`handle_boot_disk`),
both on the group's machine type. The sibling set, `siblings_needing_vms` in
`ge_worker.launch_needs`, is the pending siblings and the running ones with no provider
phase whose VM is secured and not yet released (`capacity_acquired_at` set, `ended_at`
null); quota usage already holds that VM, so counting it too asks headroom for it twice.
Each launch, preparation checkpoint and handle move persists the phase rows. If a Batch
runner handle exists, it must still name the phase's job for sizing to count its VM as
secured. A park saved during the same poll can therefore restore the sibling's launch
need before the projected phase row changes.

The pick and the waiting verdict require each eligible zone to offer every
distinct type the siblings would launch there (#2157). The quota wave estimates
how many VMs fit, and runners submit siblings independently, so a type left out
of the estimate still needs an offer. Siblings whose launches differ only by
disk size share an offer check. When a candidate has multiple predefined launch
types, Compute lists those types together per zone. Custom types and attached
accelerators use exact probes. Each sweep reads current offers.

Candidates are ranked by that live `available_vm_count`, descending, with
declared order only as the tie-break (ticket 183, reversing 164's KD1 "eligibility
is a filter, never a ranking"): a region offering a full fit always outranks one
offering a smaller wave. Stock-out evidence ranks beside quota (2026-09-28).
Every failed reservation insert writes a mark to `gcp_zone_stockouts`, one row
per `(zone, machine_type)` on the database clock, from any phase and from solo
jobs too (`attempt_ended(outcome="stockout", zone=, machine_type=)`). A
successful hold for that zone and shape deletes the mark (`outcome="held"`).
Marks younger than `STOCKOUT_TTL_SECONDS` (1800 s, one placement budget) feed
`group_eligible_candidates(stockouts=)`. A candidate is stocked out for a shape
only when every zone it offers carries a mark, and an unmarked shape beats a
marked one even with less quota room. Within a candidate, unmarked zones come
first. Unmarked candidates keep 183's order; stocked-out ones stay eligible
behind them, oldest mark first. Seeding reads the same marks, so a new group
does not start on a region another group just found empty.

The decision moves to any candidate, forward or back, under a compare-and-swap
on the index read under its row lock (`store.move_placement_decision`), so a
report read against an older decision changes nothing. A routine re-check
(`attempt_started`) re-ranks from the group's own decision and keeps it while it
has any room and is not stocked out (183 stickiness). A runner started anywhere
else is answered with the decision in either direction and follows it. The
runner makes one pass per poll: it probes each untried position of the decided
candidate once, never cycling its zones. When that pass drains with a stock-out,
it sends the candidate-left report (`attempt_ended(outcome="stalled")`), which
re-ranks away from that candidate. A stale report, naming a candidate the
decision has already left, moves nothing. A hold already held, or a queued job
with capacity in hand, is never released to follow a backward move. Without a
capacity client the observer keeps the older declared-order rule: forward only,
following the runner's own start (R4). A stall's forward step skips a region that
does not sell the shape. The non-reserving path (reserve_first off,
or SPOT) records no marks, and `_next_target` still walks declared order forward.

The GCP Batch stall-mover (`GcpBatchRunner._request_advance`) consults the
same signal on a `QUOTA_CHECK` stall: when the group's decision names the
global `CPUS_ALL_REGIONS` metric, a zone or region move cannot help, so it
waits for the next wave instead of cancelling and recreating the job. The
1800s placement timeout treats a globally-paced trial as quota-held
(`GcpBatchRunner._track_quota_hold`), the same as a Batch-reported quota
stall, so a healthy queue behind the pacer never fails `capacity_unavailable`
short of the much longer 4-hour hold ceiling. A capacity expiry that does
happen while still globally paced is recorded as
`capacity_unavailable_quota_paced` and stays retryable, the one exception to
`_record_terminal_failure`'s blanket non-retryable rule for runner reasons.

A paused GCP Batch agent that has confirmed release of its unused reservation frees its
shared VM slot. The runner stores the parked state in its handle, and that commit wakes the
dispatcher, so a job waiting for the slot is admitted. It stays out of the
held-head placement queue and has no due time. The Pause and Resume commits signal
the dispatcher. Its full pass compares the stored Batch handle with the group's
pause state in job-ID pages. Each page's read closes before signaling, and a
failed signal leaves later pages eligible for that pass. The worker records the
pause timestamp it acted on, and a successful
Resume clears the park. The deployment reconcile's dispatcher wake (every 300 s by
default) recovers a missed notice. Resume reacquires a slot through the normal preparation path.

When no candidate has room for even one VM, `GcpBatchRunner._place` no longer
creates an unbound Batch job to wait SCHEDULED (ticket 183, removing
`_unbound_position`): a global-quota bind waits for the next wave exactly
like the stall-mover above, and a genuine regional exhaustion refuses
promptly with `placement_no_capacity`, retryable, naming the binding metric
(`ge_core.gcp_batch.placement.binding_metric`). That refusal now follows only a
full pass whose re-ranked answer offered nothing untried. A job the group's
decision told "zero wave" tried no position, so when its own `binding_metric`
read then finds quota and an offered zone, it waits for the next poll instead of
refusing, since a group can flip between zero and paced waves as VMs finish.
When no configured region sells any requested shape, `declared_fallback`
(`ge_core.gcp_batch.placement`) raises `PlacementConfigError`. The launch
calls `fail_unstarted_launch` with `environment_configuration` and
`failure_retryable` false (`ge_worker.service`). `store.nack` would requeue.
A solo job places its live phase: a regrade places the grader. The chosen GPU
host is not copied into `machine_type`.
A reservation insert
that fails with `QUOTA_EXCEEDED` (every observed one names `CPUS_ALL_REGIONS`)
or `INTERNAL_ERROR` is classified by `_probe`'s `_INSERT_FAILURE_MARKS`
registry. It ends the pass and waits for the next poll
instead of crashing it, with no second insert under the same reservation name
and no stock-out mark. A grader phase never acts on the agent group's decision
after its probe, zero wave included: it keeps its hold and creates. A reservation
delete that times out (`op.result(timeout=120)`) leaves the phase's reservation
named on the handle, so a later release or reconcile deletes it; the poll goes on.

`GcpBatchHandle`'s `capacity_acquired_at` (183) marks when a VM was secured —
at the reservation hold for reserve-then-run, or at Batch's own `RUNNING`
event for on-demand, which has no earlier signal — distinct from `running_at`
(container boot). `ge_api.services.sandbox_stage` reports this as two run
stages, `acquiring_capacity` and `booting`, replacing the old single
`scheduled` stage.

## Recovery and diagnosis

When a run leaves its judge to the task, check the rubric TOML files before
investigating the connection. With a CLI proxy the worker drops an unused
judge credential and sends no key. If the rubrics disagree or their model
is missing from the saved list, choose the CLI judge and model explicitly.
A matching rubric uses that CLI directly, so there is no LiteLLM key to inspect.

- A dead worker's step moves to another process after its heartbeat timeout
  (`GE_WORKER_ACTIVITY_HEARTBEAT_SECONDS`, default 120). SIGTERM stops polling
  and gives a step in flight one heartbeat timeout to finish (on the main VM, the three
  Temporal worker containers get `stop_grace_period: 150s` so Docker waits that long, and a
  process serving several queues drains them together, `main.drain`, while a display
  preparation still running finishes, `main.wind_down`); Harbor children and
  Batch VMs keep running, and the next worker's workflow
  adopts them. A launch interrupted before its handle is recorded goes through
  `job_recover_launch`: it adopts the runner's recorded handle (for a remote
  runner a `runner_handles` row since SN-U10; `ge_worker.main` hands
  `build_services` a `PostgresHandleStore`), waits while the runtime may
  be live, fails an exhausted row, or returns the row to the queue.
- One process per host queue per work dir (`ge_worker.instance_lock`): a worker
  that serves `host` takes an exclusive `flock` on
  `<runner_work_dir>/.worker-locks/<queue>.lock` before the schema gate, and a second
  process on it exits 1 naming the holder pid. The control queue has no file lock
  (2026-10-05): the database lease (`ge_worker.control_lease`) refuses a second control
  worker for the deployment on any host. Any number may serve the shared
  `ge-runs.<deployment>`. A host-lane job routed by a process that serves no host queue
  is left unowned, with a warning naming the lane (`lanes.task_queue_for`).
- A schema mismatch, unreadable schema revision, stale connection schema, or a lost
  control lease stops polling and drains the worker before replacing its Python
  process. A control lease still held at startup (by another worker, or by this one's
  old session after a dropped connection) is refused before anything polls, and the
  process is replaced the same way to retry. Restarts wait
  5, 10, 20, then at most 30 seconds, reloading code and configuration on each attempt;
  reaching worker startup resets the delay. Ctrl-C or SIGTERM stops the wait.
  Other `WorkerFailFast` faults still exit 1. This applies to local and hosted workers;
  an immutable hosted image needs deployment replacement if its schema is stale.
  Recovery never applies migrations or bypasses the schema check.
- A stuck job: `temporal workflow cancel` its `job-<id>`, never `terminate`. The
  folded `orphans` step (`reconcile_orphans`) of `remote-lane-reconcile` releases a lost active workflow, or a temporal job in this
  deployment that failed without cancellation, has a registered retryable failure and
  an undecided current slot. The dispatcher can then start its fresh workflow. It does
  not recover finish follow-ups for succeeded, cancelled, non-retryable, already-decided
  or external terminal jobs: their rows have no durable finish-completion marker.
- Missing task bytes or incompatible schema require fixing the authoritative
  artifact or migration state before retrying.
- Capacity, credential, agent, and verifier failures must retain their structured
  stage and reason. Consult job/provider evidence rather than interpreting a
  queue status as proof that a model was reached.
- A grading replacement's failure belongs to the grader stage, including a direct
  runner failure or a demoted legacy agent-phase projection. Its source trial or
  source agent job identifies it on docker, gke and gcpbatch; the original error
  stays visible and the grader retry policy decides a runner reason's retryability.
- Job retries are diagnosed from persisted lineage and the job's workflow
  history in Temporal Web.
- 182: a runner's `failure_retryable` is narrowed, never trusted verbatim.
  `_record_terminal_failure` consults `ge_core.retry_policy.RETRY_POLICY_REGISTRY`
  (also consumed by `run_group_settlement.py` and `run_group_retries.py`) keyed by `(failure_reason,
  failure_stage)`; `capacity_unavailable` is registered for both the agent
  and grader phases. A grader-stage `capacity_unavailable` retry regrades the
  job's retained agent output only when `retained_output_ref` is present and
  the source structurally backs exactly one slot (one target, one sample) --
  older records, a multi-slot source, and anything else missing the digest
  take the ordinary per-slot agent replacement path instead. When it applies,
  the GCP Batch adapter's `submit()` starts the replacement already in the
  grader phase, referencing the digest (`RunHandle.retained_output_ref`,
  persisted as `job_submissions.retained_output_ref`) and the id of the job
  whose CAS directory layout it uses, so the VM resolves the correct
  retained trial rather than its own (Macroscope PR 244 review).

## Cutover and rollback

This section is the record of the 2026-09-25 rehearsal against revision
`0a0bcd627c72`. Later migrations chain on top of that revision, so never run
the `alembic downgrade` below on a current stack. Cutover is one stop-and-adopt with no period where both engines run.
1. SIGTERM the old worker (Harbor children and Batch VMs keep running).
2. Apply migration `0a0bcd627c72`.
3. Start the new worker with `GE_TEMPORAL__ENDPOINT=ge-temporal:7233`,
   `GE_TEMPORAL__NAMESPACE=ge-dev` and the `GE_TEMPORAL__TLS_*` lines that
   `infra/temporal/tls.sh client worker <dir>` prints. The dispatcher starts `job-<id>` for every pending or
   running `temporal` row, a terminal status kept or not, and each enters at its row's phase.
4. Check that every pending or running `temporal` row has an owner:
   ```sql
   SELECT count(*) FROM job_submissions
   WHERE orchestration = 'temporal'
     AND status IN ('pending', 'running') AND workflow_run_id IS NULL;
   ```

Rollback:
1. Stop the new worker; `alembic downgrade 466a1b2c3d4e`.
2. Terminate only the job workflows, so dataset workflows on the same server keep
   running; the query includes `ReconcileWorkflow`, so the loop stops with them:
   ```
   temporal workflow terminate --query "ExecutionStatus='Running' AND WorkflowType IN ('JobWorkflow','JobDispatcherWorkflow','HousekeepingWorkflow','ReconcileWorkflow')"
   ```
   The old worker recreates its per-row Schedules at start and does not register
   `ReconcileWorkflow`, so the terminate above has to include it; a later start of the new
   worker starts the loop again.
3. Start the old worker. The downgrade already returned reservations that were
   admitted but never launched to the old reclaim path (an expired lease on each
   `temporal` row RUNNING without a handle), and it rebuilt a waiting job's
   `pending_image_publish_*` hold from its task's or draft's org, refusing when a
   held row has neither. The old `resume()` adopts RUNNING rows that have a handle;
   PENDING rows follow the old lanes.

Both were rehearsed on a disposable copy of `ge-dev-pg` against the hosted
server on 2026-09-25 (the PR carries the transcript).

## Evidence limits

These procedures were reconciled against the worker entrypoint, activities,
workflows and store source on 2026-09-25.
[Outcome classification](../architectures/run-outcome-classification.md)
describes why a terminal job is not sufficient evidence of a valid score.

## Docker-lane image pins (2026-10-03)

A docker job that froze at least one image alias at submit launches Harbor with
`ge_core.harbor.pinned_environment:PinnedDockerEnvironment` and the alias map as
its own environment kwarg (`local_runner._render_config`), beside the three the runner sets on
every Docker environment it names: `stream` (`enable_ssh` since the Harbor 0.28 pin),
`requested_docker_stream` and, since the Harbor 0.25 pin, `auto_mounting: true`, which keeps a
trial's logs mounted on the host while it runs. Harbor 0.28 checks these kwargs against Docker's
options before the job starts; `GuardedDockerEnvironment.parse_options` drops the constructor
names GE's own classes declare (`enable_ssh`, `requested_docker_stream`, `frozen_images`) from
that check; Harbor's own names stay checked. A job that froze
nothing, or only digests named as themselves, keeps Harbor's own environment.
Before a start's first Compose command the class asks Compose for its resolved
model (`docker compose config --format json`, over the same files and
environment Harbor passes), so later-file overrides, `!reset` and interpolated
images are Compose's answer. From that model it writes
`pinned-images-<role>.json` in the trial directory and passes it as the last
Compose file: a build resolves `FROM <alias>` to the frozen digest whatever the
daemon's tag says. If the model cannot be read the start fails; nothing comes up
unpinned. Harbor must be able to import `ge_core`, which holds for the stack's
own `harbor` (`uv run` puts `.venv/bin` first on `PATH`). Tests:
`packages/ge-core/tests/test_pinned_environment.py` (two need Docker).

## Per-task source builds (GE-265)

Opted-in bundles (`[metadata.ge] image_policy = "on_demand"`) use
`SourceDockerEnvironment` in the GCP Batch phase runner. Each Harbor
environment builds on its execution VM before starting services. A recipe failure
belongs to that trial and leaves sibling trials runnable. Inspect the trial's
`image-build-environment.jsonl` or `image-build-tests.jsonl` for scrubbed build output.
Since 2026-11-18 (#2281) the trial's submitter and admins open these from a failed run group's
**Build log** button or the trial page's folders. When the grader regraded the trial, the agent
phase's build log is in the **agent phase folder** (`?phase=agent`). A gcpbatch job ends at the agent phase with no grader only when its usage record reports
nonzero trials all without agent output (so its run folder is the agent tree and holds
the log); otherwise it goes to grading
([two-VM GCP Batch](../architectures/two-vm-gcp-batch.md#an-agent-phase-with-no-agent-output-ends-the-job-2026-11-19)).
The phase runner retries cleanup from private journals after Harbor exits.
Successful builder, network, and image removals are journaled before proceeding to later
resources. Recovery accepts an already-removed builder only after a successful
builder inventory confirms its absence; failed inventory retains pending cleanup.
Cleanup failure is reported alongside the original error while retaining uploaded
evidence and any existing failure/cancellation status.

Agents on every task (on-demand builds 2026-10-08, prebuilt images 2026-10-28, baked-CLI
withholding 2026-12-16): the phase runner and the Docker lane share
`LocalHarborRunner._render_config`, which adds each harness's derived setup hosts to the
environment and only the run's route host (gateway, BYO base URL, or the accepted provider's
endpoint) plus reviewed sign-in hosts to the agent phase. Harbor applies them only to allowlist
and no-network tasks, so a prebuilt-image task that allowlists only model hosts now installs
its agent. Until 2026-10-28 every agent install on such a task was refused (the DeepSWE 1.1
forks). Since 2026-12-16, after staging frozen images on the execution host (the lane VM on GCP
Batch via `gcp_batch/runner.py`, never the control plane), `LocalHarborRunner._submit_sync`
runs an offline probe (`baked_cli.probe_job_baked_clis`, `docker run --pull=never --network=none`,
named container force-removed on timeout or interrupt, 30 s one-shot deadline, no retry) over
every restricted task's allowlisted prebuilt, plain bare-`FROM` (verified `ONBUILD`-free via
`docker image inspect`), or allowlisted `docker-compose.yaml` image when every active agent's
pinned Harbor `install()` skips via `is_requested_version_installed()`. When every restricted task
image carries `stdbuf` and the requested CLI version for every active agent,
`_render_config(..., omit_setup_hosts=True)` leaves `environment.extra_allowed_hosts` empty while
keeping `agent.extra_allowed_hosts`. On-demand source builds, `team-agent`, `user_agent`,
unsupported harnesses, public-only jobs, and mixed baked/unbaked jobs conservatively retain setup
hosts. An on-demand build refuses a harness with no knowable model host before build state exists;
a prebuilt task runs it with nothing added.

Network initialization, builder creation, and explicit bootstrap failures or
timeouts produce retryable `task_image_build_setup_failed` outcomes. Scoped client
and registry-token setup before any later recipe has the same classification,
including a deadline expiring during that setup. If Docker reports a
[truncated layer during import](../architectures/per-task-image-builds.md),
the worker also applies the startup retry policy. Recipe failures and recipe execution
timeouts remain non-retryable `task_image_build_failed` outcomes. Both preserve
the execution phase; the shared retry registry bounds eligible replacements.

New draft approvals copy the parsed runtime image policy into the accepted Task,
including source tasks whose image-reference list is empty. Existing indexed rows
still need the historical upgrade backfill below.

### Required upgrade backfill

After applying migration `265a1b2c3d4e` and installing this version of the API
indexer, run a forced pass over all stored tasks before resuming image
publication or grouped source-build admission:

```bash
uv run ge-ingest task-runtime-backfill --force --limit 500
```

If a `next page: --after <task-id>` cursor is printed, repeat the same command
with that cursor until exhausted. Retain `--force` on every page. Every page
must exit successfully; repair any reported bundles and repeat their pages
before resuming. A complete unrestricted `--force` pass is also supported.
The ordinary worker sweep cannot distinguish a fully indexed older task from
one inspected by this version: both can have a null image policy. That null is
also the correct permanent value for shared-image tasks, so it must not become
an endless rescan condition. The forced pass derives the policy and replaces
stale source-alias registry requirements from each stored bundle.

This is deployment ordering, not an automatic gate in code. No production
backfill or live cloud source-build launch is implied by local validation.

Migration `dc42a723095b` (the Analyze board's stored statistics) needs the same
forced pass after Deploy: it adds `tasks.case_key`, which only a task's bundle
holds, and the Analyze board pairs an answer-key task with its LLM-judge copy
through that key. Until the pass fills it, grader agreement shows no pairs. As
each page commits, the tasks queue trigger re-pairs every board those tasks feed.

Local-lane image staging fails a job without retry when the daemon cannot hold a
frozen image: `ge_worker.service` maps `LocalImageUnavailable`, and its
`ImagePlatformUnavailable` subclass (an image with no platform the host can run,
natively or emulated), to `environment_image_unavailable`, `failure_retryable=False`.
See [run submission](../architectures/run-submission.md) for the platform choice.

## Immutable source dependencies (GE-265B)

Before staging images, each phase checks manifest mappings against the immutable
task bundle. Uploaded output includes `source-image-approvals.json` with the task
archive digest and approved dependencies; build receipts retain local image IDs.
See [source image approval](../architectures/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

A new runner refuses protocols 1 and 2 after materializing an on-demand source task, before image staging or Harbor. Shared-image protocol-1 and protocol-2 jobs can finish. Drain legacy source jobs before deploying this upgrade because their frozen older runner images cannot gain the new controls through a worker update.

## Isolated source-build networking (GE-265A)

A source builder records network_created before any helper/network allocation. Cleanup removes BuildKit first, then its owned namespace/proxy/network, and retries partial startup through the private journal. Network setup failure stays a named, retryable infrastructure error; cleanup failure preserves evidence and the original phase failure/cancellation. No global Docker prune is involved. A builder with no state directory keeps its root in the system temp directory, where no journal scan can find it, so that root is removed when the builder object is released (and on a failed construction), even after a cleanup failure; a builder with a state directory keeps the journal for `cleanup_image_builds`.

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
expiring file owned by the trusted phase process (`source_token_channel.py`). The retired
AWS Batch lane used it. `run_phase` in `gcp_batch/runner.py` opens it only when given a
`source_build_token_source`, and the shipped phase entry point passes none, so no deployed
lane opens the channel today.
Only approved dependencies at the bootstrap registry origin enable this channel.
Image staging is separate: the shipped entry point logs the Docker CLI in to Artifact
Registry before each `stage_images` pull, because the VM's token lasts about an hour and
a grader's tree restore comes first (70,433 files took 76 minutes on job `388b30cf`).
Every recipe/import validates its host and expiry before copying the token into
the private Docker config. Renewal failure attempts to retire the grant before
waking the phase to cancel Harbor; unlink errors propagate. Cleanup attempts to
remove the file outside uploaded artifacts. Shared, scratch and
public-only tasks create no channel. Local authentication remains unchanged.

## Prelaunch supervisor exit (2026-09-10 test audit)

A child that exits before claiming its launch record can remain a zombie until
its launcher reaps it. `kill(pid, 0)` alone still reports that PID as present.
The local runner now performs nonblocking `waitpid` for the exact positive child
PID before that liveness probe. A proven exited child lets the existing
owner-bound launch-intent retirement proceed; non-child and unknown runtime
identities continue through the existing fail-closed checks.

This closes the Linux credential-renewal cancellation loop reproduced during the
CI audit, without treating a timeout as proof that a runtime stopped. The real
child-process regression failed before the change; it and the phase-renewal and
staged-unknown cases passed afterward.

### Durable cancellation handoff

A cancellation lane can publish Harbor terminal evidence before completing all
cleanup. A second worker may claim that still-pending cancellation row during
this handoff. Once `terminal_status` is durable, it reuses the retained terminal
handle and existing terminalization path; it must not call `runner.cancel` again.
The cancellation lane continues to own cleanup and retries rather than excluding
these rows and stranding their unfinished work.
Harbor Analyze cancellation records its terminal timestamp and error before acknowledgement, including jobs that never launched and cleanup exhaustion.
Repeated acknowledgement preserves the original analysis result.

## Runner code ships per job (2026-09-23)

The batch runner image carries only the toolchain: the pinned Harbor wheels,
ge-core's locked dependencies, the Docker CLI plugins, deno and
`/opt/ge/runner_bootstrap.py`. ge-core itself is the launching worker's own:
`ge_core.runner_code.process_wheels` builds ge-core and its workspace members
from the worker's checkout once per process into a temp directory it removes at process
exit, or at once if the build fails, and `RunnerCode.env` puts each wheel
in the lane's CAS by digest (skipped when `exists`) and names them in
`GE_CODE_STORE` / `GE_CODE_WHEELS` on the Batch job. GCP uses the shared CAS
bucket the VM already reads tasks from (`gs://<project>-cas`, U9), never the GCP Batch
bucket's `sha256/` (`CLAUDE.md` Storage rule 1; the full map is "Where run files live"
in [run submission](../architectures/run-submission.md)); the bootstrap's `s3://` reader went with the Harbor pin bump that moved
the runner contract anyway (2026-10-02). The bootstrap downloads each wheel with the VM's own identity, refuses one
whose bytes do not hash to its digest, installs it with `pip --no-deps --no-index`
and execs the phase module. A deployed image carries the wheels it was built
with under `/opt/ge/runner-code` with a digest `manifest.json`
(`GE_RUNNER__CODE_WHEELS_DIR`), and `process_wheels` reads them from there
before any checkout; a wheel that does not match its manifest digest is refused. A paired
control-plane build adds the private team-harness wheel to both
([main VM](main-vm.md#4-release)).
A worker with neither fails the phase `runner_code_unavailable`, non-retryable,
before any Batch job exists.

The worker and VM therefore always agree on the manifest. The image contract
(`ge_core.runner_contract`) covers the toolchain: Harbor commit, exported
requirements, bootstrap bytes and the batch-runner Dockerfile recipe. The image
records them as `ge.harbor.commit`, `ge.requirements`, `ge.bootstrap` and
`ge.recipe`. Code-only changes ship per job without rebuilding the image.
A checkout worker reads its commit and this contract together once, at startup
beside `process_wheels` (`warm_runner_code`), and every build request sends that
pair; a pull while it runs moves neither until restart, so the build's
verify-contract step never gets one commit with another's toolchain.
Readiness reports a missing or incompatible image as automatically preparable;
launches wait for the verified publication before consuming capacity, as described
below. Registry inspection failure does not request a build.

Migration `63a252230ed3` removed the old `runner_image_builds` table and worker
poller. `RunnerImageWorkflow` now supplies demand-driven preparation without
restoring that poller. The `catalogsync` target, a Cloud Run Job with no worker to
ship its code, still bakes ge-core.

## Platform provider routing — 2026-09-10

Local runner gateway detection is registry-driven. A model qualified by any
entry in `PLATFORM_GATEWAY_PROVIDERS` receives the scoped LiteLLM runtime just
as the historical `openrouter/*` route does. The CheaperInference change passed
focused runner and gateway admission tests; no cloud worker run is claimed.

A run funded by the submitter's own API key names its provider's canonical model
(`deepseek/<model>`, `cheaperinference/<model>`). The runner accepts it when the
provider's own-key row admits the id (`litellm_byok_provider_for_model`, `admits_model`),
the same shape submit admits; its gateway key maps that name to the login's entry
([platform gateway](../architectures/platform-gateway.md)). A self-hosted run names
`self-hosted/<model id>` since 2026-10-06 and the runner accepts that shape
(`names_self_hosted_model`), as it still accepts the alias a job admitted earlier
carries. A gateway entry's own name
never reaches a new job: a slash-free name that is not a self-hosted alias, the retired
`ge-ci-<job id>` included, fails with `UnsafeModelRoute: ... does not fit its gateway channel`.

## Per-recipe native build options

For explicit `on_demand` tasks, the source inspector retains Compose `build.no_cache` and the leading Dockerfile frontend reference. The builder applies `--no-cache` only to the requesting recipe and selects a frontend only from the task's exact immutable source approvals (including digest-preserving provider mirrors). FROM dependencies remain independently approved. Existing prebuilt behavior and the source build cleanup/evidence lifecycle are unchanged.


## Automatic runner image preparation (2026-10-01)

GCP records each pending publication hold in the phase handle and pauses both
placement and quota clocks until it ends; the returned handle also persists the
hold in the job row for host replacement. Preparation retains its own 45-minute
deadline. Sidecar manifest failures retain their configuration refusal and
never request a runner build. If cancelling after a permanent preparation
failure raises, polling retries cancellation while preserving the original
preparation error on the job row. The durable preparation error also converts
a later provider cancellation acknowledgement into a preparation failure.
Fresh GCP launch probes HEAD the selected tag or digest without registry caches.
Each placement pass keeps its freshly checked immutable image through Batch
creation. A later phase verifies the stored job digest again.
Replacement contract tags and digests receive the same availability check. The
inspection uses the replacement metadata it just read to verify the contract.
Missing images remain repairable. The current policy's stored verdict supplies
ordinary readiness. Matching persisted verified digests and exact publication runs
survive registry holds. Current-request identity changes clear prior preparation
results. A terminal error for the same request cannot be erased by fresh readiness.
Registry recovery and workflow assignment preserve the original 45-minute deadline.
The signer accepts its deployed revision or trusted-main ancestry before bundling authorized GE and private Harbor Git objects for a fresh managed Cloud Build worker. Controller Git credentials stay on the signer. An existing trusted receipt for the same contract remains reusable across code revisions.

Live GCP acceptance on source `fc1b6581f` rebuilt the configured stale `c68304dd`
runner into `ad3148c3`, retained the preparation hold across a worker restart,
and reused that digest for both phases of corrected NOP trial `0cc20e47`.
Both VMs succeeded, the trial scored 1.0, the secret was deleted, and both
reservations were released. The first fixture lacked `/tests/test.sh`; its
test-only image was corrected before this trial. This is GCP evidence; no AWS
VM trial was run. This acceptance predates signed v2 receipts.


The API attaches runner publication verification when it builds its services.
At startup the control worker retries held-registration recovery until it succeeds.
It then checks the current policy before opening the shared build transaction.
Failed recovery, transient probes, and superseded probe claims use the same
failure-only wait while the worker holds the control lease. A queued job uses
its own registry inspection when the shared build row is missing. Startup checks
and exact build verification write the lane verdict. A claim and the selected policy generation
keep older probes from replacing it.

Launches prepare missing or incompatible GCP toolchain images automatically.
Readiness requests do not start builds. The evaluation worker waits on
`RunnerImageWorkflow`, served by the dedicated `ge_orchestrator.runner_main`
worker on `GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE`; receipt storage remains on the
dataset queue. The job's `runner_image_workflow_id`, `runner_image_run_id`, and
`runner_image_started_at` preserve the wait through restarts. A cancelled waiter
leaves the shared build available to other jobs. Existing VMs continue to be
status-polled without preparation. Only an adapter's new-phase boundary invokes
the preparation guard before requesting its next VM; a pending build preserves
the phase wait, and a permanent failure requires confirmed runtime cleanup.
Fresh preparation requires uncached digest resolution; an unavailable resolver
keeps the hold. When a completed build returns a digest that is still missing,
the worker retries that same run within the original preparation deadline.
Probe faults retain that hold; proven incompatibility fails preparation.
VM rows already waiting on capacity or concurrency pass through preparation
again before admission. Launch guards check the image independently of the stored
readiness verdict. A successful hold clears its deadline, so a later phase starts a fresh bounded wait; an existing terminal preparation error remains terminal. Phase preparation configuration errors
cancel and terminalize the job after its runtime confirms that it stopped.
GCP recovers an already-accepted intended Batch job before guarding new creates.
Runner holds retain the durable handle's agent or grader phase in progress.
An idle phase commits a shared VM slot under the admission lock before resuming. The claim remains counted across quota and image holds, and the worker checks the exact committed handle before allocation. Confirmed no-allocation waits release the claim without resetting clocks; uncertain creates retain it for recovery.

`RunnerImageActivities` first inspects the provider's contract-specific tag in
the configured repository. It resolves the tag to a digest, then verifies that
immutable image's linux/amd64 platform, toolchain labels, and provider bootstrap
entrypoint. A registry outage or permission error retries inspection; it does
not count as a missing image. A compatible publication is reused.
Only manifest-specific absence diagnostics trigger a build; unrelated HTTP 404s
remain registry faults.

When publication is absent, the controller stages generation-pinned GE and Harbor Git bundles and generates the Cloud Build configuration from deployed code. The fresh worker has an immutable toolchain, fresh HOME, TMPDIR, uv cache and Docker daemon. A trusted bootstrap obtains a short-lived token for the dedicated build service account before selected source executes. The worker checks out the exact revision, verifies its contract and runs `build_batch_runner_image.py --no-push`.

Cloud Build pushes the configured contract tag and returns its immutable digest. The signer independently inspects that digest before signing; source stdout cannot select the result. A durable, generation-fenced submission intent lets retries rejoin an accepted build after a lost acknowledgement. Queueing is capped at two minutes and execution at 25 minutes, clipped to the remaining activity deadline. Each activity attempt has a 30-minute limit; three attempts with five-minute backoff must fit inside 45 minutes. Heartbeats retain that intent; cancellation targets its exact accepted build ID. Managed teardown removes worker state; source-object cleanup names only the accepted storage generation.

Each signer submits builds with its host-specific Cloud Build topic and consumes
only that topic's subscription. Notices for locally registered owners are hints;
the owner reads authoritative provider state. A notice arriving before the build
ID is persisted may be acknowledged: the post-accept, recovery or deadline
snapshot covers it, and a restart reloads the durable intent.
Registration precedes the first snapshot; restart, activity retry and subscriber
reconnect snapshot again without creating another accepted build. Subscriber
outages keep the activity heartbeating while Pub/Sub retains notices for seven
days. The existing estate reconcile publishes one deployment-scoped recovery hint
every 300 seconds by default on the separate `ge-runner-build-recovery` topic.
On the main VM, `infra/main-vm/compose.yaml` sets
`GE_WORKER_BUILD_EVENTS_RECOVERY_TOPIC` on `worker` from `GE_PLUGIN_RUN_PROJECT`
in `deploy.env`; with no project it renders empty and no hint is published.
The worker can publish only to recovery. Cloud Build and the configured build
service account can publish to that host's topic. Provider hints coalesce into
at most one active-owner wake per 300 seconds, with no idle reads or sidecars.
The same signer preflights both subscriptions and permits one outstanding message
per stream. The build account can flood its host topic and delay provider notices;
the separate recovery stream still serves active owners. Recovery never parses
build status or writes sidecars;
one fixed window coalesces all publisher tuples into at most one active-owner
wake every 300 seconds. An early hint stays pending on one one-shot deadline;
that callback never reschedules itself. Idle recovery creates no timer or reads.
A missed notice is repaired within 300 seconds plus delivery and provider latency
at the default worker schedule while both processes are healthy. A retry on a
different host with the same build settings keeps the original topic and relies on recovery or its deadline
snapshot; it does not receive the first host's provider notices. Historical intents
are not scanned. The 60-second
uncertain-submit deadline and activity deadline each make one final snapshot
before refusal or cancellation. The activity reserves 210 seconds for its bounded
ten-second final read and cleanup. No step or log stream is added: runner signing
retains its existing start/completion contract, and failure reads final step facts.
Cancel cleanup of an uncertain create first reads Cloud Build directly, including
while its subscriber is unavailable; an absent build keeps the existing uncertainty
wait. Duplicate hints cannot authorize a create or replace the durable intent.
Deploy both topics, subscriptions, scoped IAM and worker recovery producer before
activating the signer; missing subscription settings or readiness fails startup
before it accepts Temporal activities.
Drain builds submitted without a host topic before upgrading the signer. Host
topics isolate notifications when a controller lacks project-wide build access.
The event stack's `project_id`, signer's Cloud Build project and worker recovery
topic must name the same project; the stack provisions no cross-project event bus.

Uncommitted toolchain changes cannot be published under a commit's identity. The contract-specific tag does not overwrite another branch's toolchain.

Hosted control-plane images carry `/opt/ge/runner-code/runner-contract.json`,
selected by `GE_RUNNER_METADATA`. It records the build's source commit and
expected toolchain even though the runtime has no repository checkout. The
descriptor must contain a nonempty string contract; incomplete metadata raises
a configuration error before image compatibility checks can be skipped. The
contract includes `ge.recipe` over provider Docker instructions, bootstrap, the
build script's static local Python import closure and selected backend settings
and hooks, alongside Harbor and dependency labels. Leading docstrings, comments
and formatting do not change it. Other job code still ships per job.

A checkout worker finds its root by walking up to a `.git` (directory or worktree
file) and reads `HEAD` from the repository files, once per process, with no git
subprocess; git runs only if those files cannot be read, and a checkout whose
commit cannot be resolved fails with the command, exit status or signal and stderr
instead of looking like a deployed install. When no toolchain contract can be
computed, the build request reports uv's command, status and stderr (or `uv not
found on PATH`) in its configuration error.

Signed v2 publications require the runtime public PEM and the builder's separate
private PEM, configured once as described in
[runner-build setup](../../infra/beast/runner-publications.md). Missing or mismatched
keys refuse preparation before evaluation attempts. The public key fingerprint
scopes both workflow IDs, so legacy unsigned results and old signing authorities
cannot block a new build. Both completed build results and queried publications
must verify against runtime trust outside Temporal. Runner builds now route to
`GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE`; receipt storage remains on the dataset
queue. Run `ge_orchestrator.runner_main` with the private PEM on a dedicated
trusted controller. It requires explicit `GE_RUNNER_PUBLICATION__CLOUD_BUILD__*` settings for the project, location, source bucket, dedicated build account and immutable toolchain image. The controller has no source-execution Docker daemon; fresh managed workers use restricted runner-repository credentials. The catalog worker refuses signing configuration and uses a separate dataset registry. Provision and verify the managed toolchain and IAM boundaries before enabling signing.
The first launch after this contract extension needs a new publication unless
one already exists. Manual `make build-batch-runner` remains an operator tool,
not a required launch step.

Apply migration `c81a9e20f601` and deploy API, evaluation worker, catalog orchestrator, dedicated runner builder
and web together. Before enabling signing, complete the managed-build setup and verify that catalog and build accounts cannot read the private key or obtain controller authority. Downgrade clears preparation holds on finished jobs and refuses while
unfinished jobs still hold them. An orchestrator still running the old code cannot serve the new workflow.


### Live preparation validation before receipt signing (2026-10-01)

Against the existing local Temporal server on an isolated dataset queue, three
concurrent callers per provider joined one workflow run. The activities built
clean commit `8a0be9238f2609c0d88ac3d4e1fcf1f3100b406f` on Beast and verified
contract `6742b33d06af5928`. GCP published digest
`122e3177588b70642a93721e60d7bf37f0aa04de7850d936dfdf3a35baa82fe5`;
AWS published `436a58a98c53a033aa7619c1acb1dea5bb3855395aa1b94cc2ca0271969b38e5`.
A second workflow per provider reused the same digest without rebuilding.
The isolated feature app discovered both publications and changed readiness to
ready. This validates publication and discovery, not a paid evaluation launch,
AWS job-definition registration, production IAM application or deployment.

## Continuation kwargs at render (2026-10-02)

`_render_config` splits a harness's continue-until-budget kwargs from the rest before
launch-option admission. They reach Harbor only in the exact shape the
`CONTINUATION_SUPPORT` row produces and only when the job config's `continuation`
record lists the harness under `applied`; anything else refuses the launch as an
unsafe route.

## Sampling kwargs at render (2026-10-04)

After the continuation split, `_render_config` splits off the `sampling_<field>`
kwargs of an agent whose `CustomAgentBinding.run_sampling_fields` declares them
and validates each against the sampling registry (`split_sampling_kwargs`). A
value outside its range, or a sampling kwarg on an agent that declares none,
refuses the launch as an unsafe route. Studio admission's frozen-route check
also fails a queued job whose route sampling no longer matches its model's,
or whose frozen judge sampling no longer matches a self-hosted judge's. A hosted
team has no job route, so the check reads each seat's binding instead
(`_frozen_seats_refusal`, 2026-12-24). `_seat_run` hands a seat whose agent
declares sampling kwargs the ones its binding froze.

Since 2026-10-07 the same check fails a queued job whose route froze another KV
cache type or other extra arguments than its Studio model holds now, a route that
froze neither included once the model has one. When admission loads a model
itself, `_auto_load_options` sends the settings of that model's last load with
its context length, lanes and variant, and the live status read stores the
loaded model's reported settings on its row as it stores the variant
(`okf/architectures/self-hosted-model-relay.md`, Load settings per model).

## Test driver claims named jobs (2026-10-02)

`ge_worker.testing.launch_next` takes an optional `job_ids` filter and passes it to
`bind_all` and `store.claim`, so a test on a shared worker database binds, readies
and launches only its own job.
`test_live_acceptance` uses it; production claiming is unchanged.

## Batch grader cancellation

Explicit Cancel on a run group outside a campaign wakes the dispatcher after commit.
The full dispatch pass signals current owned Batch graders that may still be
unstarted in the same job-ID pages as Pause and Resume. It checks the durable phase
first, since a worker can save the grader handle before publishing it
to the job row. Started graders and requests already sent need no repeat signal.
The dispatcher and placement observer read the same grader-only intent on the job,
so reopening the group leaves earlier requests deliverable. A replacement job starts
with no request. The worker settles an issued cancel on a Batch event, then saves
the original request time and any retained agent output in its terminal checkpoint.

## GPU run groups (2026-10-02)

Group sizing reads the job's `gpus` kwarg through `placement.phase_placement`: a GPU job's group is sized and seeded on its GPU shapes (T4 then L4 for worldauditbench-threejs), never the estate's CPU types, and siblings submit the decided GPU shape as `machine_type`. In a group mixing GPU and CPU tasks, the observer hands each sibling only a shape of its own class (for a GPU task, one of its own shapes); otherwise it follows the decision's candidate index with no shape, so neither class chases the other's shape. A CPU job places exactly as before.

## Durable runner preparation (stack layer 6)

Held runner-image heads, grouped by deployment, identity and exact pinned digest
(or unpinned), carry `runner_image_retry_at`, a database-clock one-shot deadline.
The dispatcher logs `held runner image wake delivered job-<id>
source=deadline due=<time>` when its due pass signals a held head at that deadline;
look-triggered wakes, including recovery looks, log `source=look`. A successful head logs `held runner image group released
head=<id> followers=<count>` after commit; each signalled follower still waiting on
an image logs `runner image wake delivered job-<id>`. The recurring
`held-preparation-retry` row and its handler are removed; a reconcile input that still
lists the row fails that row's child with an `AttributeError` each time its 30 s
period comes due, until a control worker's start configures the loop. The loop's other
rows keep running.
Cancellation or a missing workflow transfers the earlier retry to the next head.
An owned pending registration with a retry follows registered holds in that group and
can inherit the departing head's deadline before its registration finishes.
An unarmed successor inherits any later delivery deadline; an armed one keeps its
own delivery deadline. A preparation failure, successful pin or identity change commits an owed
handoff; the dispatcher's start or wake pass drains it and arms an unarmed head
before due delivery. A busy group or locked head keeps its asks while other groups
proceed; a successful release notifies the dispatcher in its own commit. The reconcile's wake
recovers a lost notice, once per reconcile period (300 s by default, never under 60 s).
An ordinary cancellation transfers the timer without an extra probe.
After a crash the committed ask arms an unarmed successor on a dispatcher pass; a departure
without an ask relies on startup recovery.
An unconfirmed NOT_FOUND leaves the owner for orphan reconciliation to release.

A missing or invalid runner publication key is isolated to its image lane during
control startup and admission. The controller retains the last selected SQL policy.
Its live lease records a configuration refusal for that policy even before the
first check and fences pending probes. Other queues continue. A policy-aware worker
with a local publication-key fault preserves the selected proof and original
45-minute deadline while waiting for a healthy worker.

Unavailable source or toolchain metadata uses the same bounded configuration hold
instead of permanently failing an unlaunched trial. Failed local dependency
exports are retried; only successful digests are cached. Recovery preserves the
selected proof and original 45-minute deadline.
An unsuccessful Git source lookup, including a child process aborted by SIGABRT,
also enters that hold and retains the command failure in its configuration cause.

At a RUNNING phase boundary the worker retains the exact shared build run and original 45-minute preparation clock on the job row; a queued row waits on its deployment's shared preparation verdict instead (`temporal-orchestration.md`, Admission and launch, since 2026-10-30). After starting a build, it rechecks the selected policy under the workflow-owner fence before committing the exact run. It returns the ordinary wait and consumes the result on its next look under the existing current-policy check, so recovery can rejoin that run without accepting a superseded selection. A published digest still missing from the registry waits within that original clock, including when the refusal contains operator guidance. New phase launches bind preparation before attempts and capacity; live accepted jobs recover without rebuilding. Late joiners may replace execution-timed-out runs within their original budget; application and activity failures remain terminal. Migration c81a9e20f601 follows main 3b8d5f2a0c6e and adds the hold columns and validates the new wait reason after releasing its DDL lock. Readiness/UI activation is supplied by the next layer.

Queued VM completion is admitted only when its provider, repository, contract, signing authority and full configured reference match the deployment/environment policy selected by the control holder. A stale completion, including an identity change between ADMIT and LAUNCH, returns to PREPARE with obsolete run/digest/error cleared, any admission-charged attempt restored, and its active hold deadline preserved; incomplete current proof also waits, while stored permanent errors remain failures. Mutable-tag digests require a signed publication receipt before retention, and exact rechecks preserve that verification without substituting another digest. Initial launch submits the persisted immutable digest through a job-local adapter and does not read the registry; phase selection never adopts that image into the shared runner. VM adapters supply the explicit preparation capability, and an unsupported VM adapter refuses preparation.

A launch of a stored runner digest makes no registry call (2026-11-30), so a missing image fails when Batch pulls it and the `preparation_builds` verdict stays. Queued rows read that verdict and do not inspect the registry (2026-10-30). A RUNNING phase boundary still probes, and no inspection result is cached in the worker process. A local publication-key fault at launch returns the job to that policy wait and restores its admission-charged attempt; a stored preparation error still fails the unstarted launch. Job-local adapters and private probes share the registered GCP runner's lazy client owner; transport recovery replaces that bundle for all copies, and only the owner closes it.

Migration tests that intentionally refuse a downgrade, including the identity-deletion tombstone guard, own disposable migrated databases: earlier autocommitted DDL can change a constraint before a later refusal rolls back the revision stamp. The tombstone/remote-write sequence failed before isolation and passed afterward; all 25 identity-lifecycle and worker disk-write checks passed. Their assertions remain intact, and they cannot leave the shared test schema reporting the new head with the old wait-reason constraint.

Phase preparation commits the held handle before external probes and commits the credited placement clock before allocation. Each checkpoint verifies ownership, status, cancellation and handle equality before commit and through a fresh unlocked read afterward; provider I/O leaves cancellation writes unblocked. The adapter checks the existing phase before saving create intent and checks the saved intent again immediately before Batch creation. A new host recovers the pause from SQL even if the previous poll never returned. The resumed VM-slot claim is also awaited into `runner_handles` before provider creation; a failed handle save prevents creation and retains the counted slot.
Before starting a new publication workflow, the evaluator signs its current provider, repository, contract, committed source and publication authority with its own mode-0600 admission key. Rejoining an exact stored run needs no new issuance. Configured-image readiness and ordinary API reads need no private admission key; the signer verifies admission before registry or cloud operations. Key distribution is supplied by the rollout layer.

Image preparation applies to lanes with a container bootstrap. Host-driven Harbor lanes skip that image-proof gate and keep their existing readiness checks.

Migration b95e8a0c7d21 follows c81a9e20f601 and stores that selected policy. The control holder publishes it through its existing lease connection before serving activities; shared workers cannot replace it. Incompatible policy-aware workers wait within the original preparation deadline and preserve another generation’s proof, run and error. Explicit configured-reference changes invalidate queued proof; unchanged references retain exact pins and Temporal build IDs remain shared.

Placement tests that launch directly through `test_placement_decision._launch` create the selected policy with `ge_worker.testing.select_runner_policy` before preparing the synthetic runner. They assert the composite identity of the request and configured reference, the immutable digest, and completed preparation before entering the launch path; placement assertions remain unchanged.

For the initial rollout, migrate and restart evaluation workers predating this policy protocol before activating automatic holds. Existing binaries do not consult the new selection table. The policy migration refuses downgrade while unfinished jobs depend on a selection, preparation hold or composite proof, including when the policy row is missing.

The worker executes benchmarks populated through [owned-version append](../datasets/custom-benchmarks.md#owned-generated-tasks) through the same run-group path.

Owner-confirmed run deletion refuses retained regrade sources (unless the regrade is
selected too, then purged first), recoverable group results and public canonical scores. Another
judge's grading of the run (`grading_purpose = "additional"`) is added to the preview and purged
with it, whoever added it. A purged imported snapshot cannot supply
agent evidence for a later retry. See [run deletion](../architectures/run-submission.md).

## Skill2Env (removed 2026-11-21)

Skill2Env was removed on 2026-11-21 (#2571). The worker registers no `skill2env_generate` kind, creation backend or conversion phase admission, and migration `20261121_skill2env_retire_live_jobs.py` fails any conversion still pending or running.

## Studio settings reservation (2026-10-07)

API-initiated Studio loads reserve the endpoint before waiting for running trials.
The worker admission pass holds new jobs on that endpoint until the reservation
clears or expires. The shared admission transaction lock serializes reservation
creation with count-and-claim; the model load runs in a background task. Its
identity and outcome are stored in `studio_load_jobs`; API and worker retain
only task handles locally. An expired lease reads as interrupted and permits a
new queued request, fenced from the old one; no sweeper restarts it.
One queued job consumes a worker-started failure in the same transaction as its
failure; a page-started failure is not consumed by worker admission.
Missing live context fields preserve previously observed values. Entry and judge context
snapshots are both compared with the refreshed facts before admission.
The endpoint row records each reached Studio lane status attempt, including a
failed or cut read, so a worker restart keeps its existing refresh window; a
dispatched load that fails, an API change to facts the worker can overwrite, or a
route/source change advances its version and keeps that timestamp. A worker that
restarts inside the window after a failed load reuses only an unconsumed, worker-started
failure for the same model alias, refusing the run with that retryable failure; for any
other stored state it joins the running load or starts one, except that it waits
while another alias is mid-load on the endpoint or a running or admitted job is using
it. A run whose frozen build drifted is never admitted on the
drifted build. It is refused when a load succeeds, and
it gets a retryable load failure when a load fails.
The worker briefly checks due rows with a nonblocking lock and releases it before
probing; a separate publication lock skips busy or changed endpoints. It records a
reached attempt but rejects facts if the version changed.

## Reading the launch form

Agent, Grading and Execution group the existing inline launch inputs for single-task and benchmark runs. Diagnose worker admission from the submitted configuration and job state; the visual groups introduce no worker phase or execution policy.

## Slow run-group pages (2026-10-11)

The API reports header, SQL, connection and auth timings through
[`Server-Timing`](../architectures/gcp-control-plane.md#measuring-api-read-latency-2026-10-11).
Use those measurements to distinguish page-query latency from worker dispatch
latency before changing the worker count.

## Search v2 builds

Find the execution name and target content generation in the control
workflow's `search_v2_build` result. For a matching `ge-run-events` entry,
the worker commits a `search-v2:execution:<full name>` notification on
`ge_worker_queues` before acknowledging delivery. The waiter subscribes
before its first GET and reads again on that notification or reconnect.
If the event is lost, it makes a final read 28 minutes into the 30-minute
pass. A read already in progress at the cutoff counts as that read.

Check the provider outcome and the [published generation](../architectures/catalog-search-index.md#publishing-and-refreshing-search-v2)
separately. A failed execution can leave a committed version. On workflow
cancellation or expiry with an unsettled execution, `search_v2_cancel`
requests cancellation by the recorded name. Check the execution before
assuming it stopped. A lost launch result leaves no name for cleanup.

## Plugin runs (2026-10-11)

Staging persists owner-only provenance when recorded inputs include a private skill
execution. Reports retain that protection after source jobs are removed, including
round reports discovered during staging rather than named at admission.

The job is always called as the impersonated Batch worker account (`plugin_run_jobs`),
which holds the executor role and `run.viewer` on it; the VM's own account holds neither,
so the usage rebuild of a build with a billing pass reads the job's template through the
same helper.

Task QA skill refinement uses this same workflow with a `refinement` target. Its
execution instruction names the analysis ID; the candidate takes its distinct
refinement ID from the retained packet. No evaluation trial starts during induction.

A plugin analysis is no job, so no lane claims it. The control worker's dispatcher pass
`dispatch_start_plugin_runs` starts one `PluginRunWorkflow` per queued analysis its own
deployment launched (`analyses.deployment`, `ge_worker.plugin_runs`): a laptop stack and the
VM share Cloud SQL, and each starts only its own. A row an older API wrote has no stamp, and
the first worker to look claims it; stage, launch and finish skip a row another stack owns. It stages the inputs, refreshes a sign-in due within its provider's `preflight_lead`, writes the run's secret (the value a trial of that CLI gets, from `credential.agent_secret`), runs one execution
of the Cloud Run job `GE_WORKER_PLUGIN_RUN_JOB` (default `ge-plugin-run`), or, for a manifest with
`lane = "gcpbatch"` (2026-11-11), one GCP Batch job `ge-plugin-batch-<32 hex>` on the same image,
labelled `ge-user` with the launcher and `ge-organization` with `analysis.organization_id` when each id matches `[a-z0-9_-]{1,63}`, and otherwise unlabelled even where Google would accept it (#1796, STA-65; a Cloud Run execution takes no labels)
(`BatchPluginJobs`; `LaneJobs` routes each later call by the job's name, so `ge-plugin-run` stays on
Cloud Run), waits with no timer until the execution's end on `ge-run-events`, or for a Batch job on
`ge-plugin-batch-events` (`batch_events.PLUGIN_BATCH_EVENTS`, `GE_WORKER_PLUGIN_BATCH_EVENTS_SUBSCRIPTION`,
which reads the job id at the end of the message's `JobName` and wakes the analysis whose execution ends in it, since Batch names the project by number and the stored execution by ID), or the worker's
batched reconcile for a missed event, sets `analyses.look_at` and signals `wake`, cancels a running execution once its analysis is no longer queued (cancelled, or
already filed by another execution), and files the result before deleting the secret. After requesting cancellation,
finish reads the execution state before cleaning files of a deleted analysis. It retries
while the execution is still running or the state read fails. A retryable cancellation,
status, secret-read, rotation, result-read or filing/cleanup failure keeps the secret
for retry; cleanup removes it only after successful completion. Missing secrets are
idempotent, while transient secret-read failures propagate. A plugin with roles (2026-11-08) mints a
gateway key and writes a secret per role at launch, and finish releases each role's route on its own and
deletes every role's secret (`Launched.extra_secrets` and the run's `analysis_role_picks` name them); a
failed revoke leaves only that route ended and unreleased. Gateway cleanup retries
the route's exact mint version, including its role-specific `route_id`. Each legacy
no-input cleanup activity logs `gateway cleanup legacy pass (no input)` at INFO;
versioned passes do not. Deleted
analyses retain deployment and execution in
`deleted_analysis_runs`, so a lost launch activity result does not lose shutdown
authority. A launch completing after deletion commits its handle before requesting
cancellation; finish can recover that handle even if cancellation fails. If recording
the handle fails after launch, a typed activity failure carries the execution and
secret references to finish, including when a second cancellation interrupts its
cleanup request. Workflow cancellation waits for that response and remains
cancelled after recovering the handle. Deleted-result cleanup retains observed final
token counts before removing files. Once the
execution is terminal, finish uses the retained agent to publish a refreshed sign-in
before deleting the run secret, even when the analysis is gone; credential revocation
and replacement still prevent publishing. This requires the launch result
(secret version/source reference); the retained record stores no secret metadata. A slow staging (a whole round's
files) shows as a long `plugin_run_stage` activity, not a lane stall. Input reads
and uploads, including the surrounding database transactions, heartbeat with a
one-minute timeout. Each attempt has a one-hour deadline; an attempt cut by a restart or a
fault retries with no attempt cap (`RESTART_SAFE`, 2026-11-02), and a refusal fails the run at
once. A stored tree's listing reads its manifest once per resolve (`run_file_pages`), not once
per directory: run group 7036925a's 42,000-file trees list in about 4 s instead of over 30
minutes. Previously scheduled activities keep their old timeout.
Without
`GE_WORKER_PLUGIN_RUN_PROJECT` and `GE_WORKER_PLUGIN_RUN_SERVICE_ACCOUNT`, each run fails at
launch saying the deployment has no plugin run job; on the main VM both come from Terraform
through `deploy.env` (`okf/runbooks/main-vm.md`).
The shared `heartbeating()` utility, kept in `ge_api.activity_heartbeat` and re-exported by
`ge_worker.activity_heartbeat`, serves job, plugin and dataset activities without loading the
job service stack when plugin activities are imported.

The worker named-object client uses `gcp_worker_credentials`, matching its Cloud Run
and Secret Manager clients; CAS `plugin-runs/` cleanup needs its scoped delete grant.

When deleting named plugin-run files, API deletion and late worker finish retain a
valid report root from any bounded result document they observe. API deletion
commits all observed roots using its current session before locking deletion rows,
then reloads the root and revalidates permissions, state and the plan under locks.
This needs one connection at a time and preserves roots across later file/commit
failures while leaving rows retryable.
Filing that loses
to cancellation or deletion retains both the original and normalized report roots.
This preserves known roots for manual cleanup, not atomic publication: an aborted
upload or a result arriving between the read and prefix removal can still leave
unknown CAS objects, which the sweep deliberately leaves alone.

Comparison analyses wait in staging while a source is queued, without starting a container or holding a timer: the comparison's row records the 24-hour deadline as its `look_at`, and a source's status change sets `look_at` on every comparison that lists it. A failed or cancelled source fails the comparison with a request to retry that source and create a new comparison. After 24 hours still waiting, it fails with a retry instruction. Once sources are ready, the comparison uses its own plugin execution. Round staging preserves a private previous report's visibility restriction.

### Trigger-started runs (2026-11-07)

With `GE_WORKER_PLUGIN_TRIGGER_PROJECT` set (production only; unset, nothing below runs), the control worker starts one consumer per plugin that declares `[trigger]` (`ge_worker.plugin_triggers`, built in `main.py` beside the provider events). Each pulls its own `projects/<project>/subscriptions/<manifest subscription>-<deployment>` as the Batch worker account, so a laptop pulling production's subscription is the reason the project is a switch. A pull that finds nothing returns after 20 s so a stop is noticed; there is no other timer.

A pulled batch is one intake call, since a notice only points at the source. The intake runs in a thread with the plugin's stored state (`plugin_trigger_state`) and returns events and the state to keep. Each event launches in its own commit through `launch_plugin_run` as `plugin_settings.updated_by`, and the state is written after the last one. The batch is acked after that. Outcomes:

- **Off, not set up, or the settings admin inactive:** no intake call, the batch is acked, a line says why. The cursor stays, so switching the plugin on reads what arrived meanwhile.
- **A refusal at launch** (revoked key, a plugin the admin changed): the earlier events of the batch stay launched, the state is not written, the batch is acked, and the next notice reads the same source again. Nothing is retried on a timer. Since 2026-12-05 (STA-446) a plugin whose manifest names `[trigger] refused` is told each new reason once; the reason stays in the `trigger-refused` row the consumer keeps under `<plugin>/consumer`, apart from the plugin's own state, until a launch that queues a new run clears it in that run's own commit, and a hook that raises fails its batch like any other failure below (`okf/architectures/run-analysis-plugin.md`, "A refused launch is told once per reason").
- **Any other failure** (the source is down, the database fails): the batch is nacked and the loop waits 5 s before pulling again. A redelivered event key starts nothing, because `analysis_events(plugin, event_key)` is unique.

An event run reaches `PluginRunWorkflow` like a click's: `dispatch_start_plugin_runs` finds the queued `event` analysis. Its staging reads the verdict from `analysis_events` and publishes it as `event.json` in the inputs folder.

**Alert triage (2026-11-08)** is the first plugin to ship this whole path (`okf/architectures/alert-triage.md`). Its manifest names the subscription `alert-triage-gmail`, so the worker pulls `alert-triage-gmail-<deployment>`; the plugin stays Off until an admin sets both roles (`triage`, `executor`) and saves the settings. A run has two roles, so launch mints two gateway keys and writes two secrets, and finish releases both as any roles plugin does. The job runs the plugin's `before` and `after` steps as its own account (`ge-dev-plugin-run`), which now reads four secrets by name (`infra/control-plane/dev/alert_triage.tf`): the worker still writes each run's own secret, and Terraform grants only these four. An `after` failure fails the run with `the plugin's after step failed: <error>` and the report and usage are still filed. Nothing in the worker changed for it.

## A first finished run (2026-12-29)

After `store.ack`, `_ack_terminal` asks for the account's `first_run_finished` moment when the status is
succeeded, the job is a `harbor_run` and it has a submitter. The ask runs once that transaction commits and a
rollback drops it. The write and the send run beside the job, so neither holds up the acknowledgement ([ADR-0116](../adrs/adr-0116-account-moments.md)).

## Compute usage metering (2026-10-18)

Every Batch and Cloud Run attempt is written to the compute usage books before
its machine starts. `_ack_terminal` closes the ones still open. A failed write
is logged and never refuses the launch. Where `usage_close_enabled` is set,
`remote-lane-reconcile`'s `usage_close` step closes open attempts of marked
terminal jobs, including jobs finished without an ack. When idle it reads only
pending marks. See [compute usage metering](../architectures/compute-usage-metering.md).

The next step, `refinement_close`, does the same for refinement jobs
([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)): it asks Batch for each admitted job
whose usage line is not closed (`refinement_jobs.booked_at` is empty), books it and ends the
job's access. It runs where `usage_close_enabled` is set, and needs no message. With
`GE_WORKER_REFINEMENT_EVENTS_SUBSCRIPTION` set, the control worker also reads Batch's messages
about these jobs and books each one at once, whatever `usage_close_enabled` says; empty, only
the step does it. A job that could not be booked is logged as
`refinement job <Batch job> not booked`, and is tried again.

In a build that registers `compute_usage_stored`, the control worker with
`usage_close_enabled` also consumes the shared compute usage view asks on Cloud SQL and
records alerts for the first rebuilt total above each organization's monthly spend
threshold. That build's control worker on an isolated Postgres database rebuilds its local
views.

The same reconcile's `activity_counts` step folds `activity_in_flight_deltas`
and prunes 1 ms `activity_launch_buckets` past 30 days (one read, zero commits
when idle). The `ge-billing` Cloud Run job imports the bill and prices the
books in a build that has a billing pass; since STA-1061 slice 1.10 this repository has none. The Task QA close runs inside the finish guard so its secret is always deleted.

## Run-ended events (2026-12-23)

Where `GE_API_REFINEMENT_SERVICE_URL` is set, the control worker sends each workflow's
[run-ended event](../adrs/adr-0093-workflow-run-ended-event.md) to that service
(`ge_worker/run_end_events.py`). It wakes on `queue:run-end-events`, at start and at the next
event's own time. The reconcile's `run_end_events` step sends that wake again when an event is
due. Calls still open when the worker stops are dropped, and the next worker sends the same
events. A local worker (`GE_ENVIRONMENT_NAME=local`) sends and wakes only on a database that
`mise run dev:db` made; on any other it leaves the events to that database's own worker.
[The service's runbook](refinement-service.md#when-a-run-ended-event-doesnt-arrive)
says what each `last_error` means.

## Data removals (2026-12-24)

The same loop, the same address and the same Google account have the service stop and then
remove what it holds for a [deleted workflow or a closed
account](../adrs/adr-0096-deleted-data-is-removed-on-a-date.md)
(`ge_worker/data_removals.py`). It wakes on `queue:data-removals`, at start and at the next
row's own time in `data_removals`. A local worker runs it only on a database that `dev:db`
made, never on production's. The reconcile's `closed_accounts` step dates each account closed
since the last one and shuts its workflows, which wakes it, and takes the date of one opened
again away. Its `data_removals` step sends a lost wake again.

The app's own part needs no service: the reconcile's `kept_workflows` step deletes the traces
of each workflow whose date has come, one workflow in one transaction.

## Prepared display queue (2026-10-18)

A worker serving the `control` queue also runs one serial display-preparation consumer.
It leases `display_projection_jobs` for 300 seconds and stops with the worker. Source
updates preserve a new queue generation while a lease is active, so the consumer
cannot acknowledge content it did not prepare. Failures back off, doubling with no
ceiling, and stop after five attempts; no registry row wakes the consumer (the
`display-preparation-asks` row went with PR 35a, 2026-11-17), and the display retry endpoint
can explicitly re-enqueue a failed projection.

`ge-ingest display-backfill --kind task|trial --limit 100` enqueues one UUID-ordered
page and prints its next cursor; pass that UUID with `--after` for the next page.
`--drain` prepares queued work serially, and `--dry-run` rolls back the enqueue writes.
Since 2026-12-29 (STA-1839) a page also queues finished trials with team seats or steps whose rows in
`trial_actor_metric_projections` are missing or old. The migration that adds the table fills nothing, so run
`--kind trial` page by page once after that release to measure earlier trials.
Use the release's worker restart after deploying this code; an old worker process has
no display consumer. Raw task bundles and run artifacts remain in their original stores.

Focused display-consumer lifecycle tests cover control-only startup, unexpected completion or cancellation, and SIGINT/SIGTERM draining before resource cleanup.

## Human-review display repair

The worker's `remote-lane-reconcile` housekeeping sweep runs
`prepare_human_reviews` as an isolated step at the reconcile cadence (default 5 minutes) to recover
pending preparation left after a finish or retry event. An idle pass sends one probe statement
and rolls back, with no commit: no raw request is queued, seeding is finished and no recipient
waits on this deployment. It logs `human review idle deployment=<name>` and reads no run or round
history; a probe error takes the plain due pick, as a failed shadow read does, and logs
`human review shadow read failed`. Any other pass ranks outstanding
recipients and unresolved requests alongside the full selector before claiming up to 25
owners. The full selector
includes a job finish or automatic retry decision (`automatic_retry_evaluated_at`)
after the task's `review_prepared_at`, a never-prepared launch joining a round,
or any round in that scope and family with `artifacts_pending`
(`publishing` in `services/worker/src/ge_worker/human_reviews.py`; the API's unchanged check
reads only the latest round via `_collection` in
`services/api/src/ge_api/services/human_review_access.py` and `_unchanged` in
`services/api/src/ge_api/services/human_review_preparation.py`).
Running jobs are never polled. Their own finish event prepares them, the start-time retry
drain prepares each source it settles once its decisions commit, and a joining launch is
taken once because preparing stamps its scope. The stamp skips a never-prepared group
the pass did not see, so a launch that joined mid-pass stays due. The pass orders by `review_last_attempted_at`, falling back to group
creation time, then locks the rows with `SKIP LOCKED` and commits the attempt stamps
before preparing anything.

Groups that share a task's comparison (one benchmark's shared groups, or one owner's
private groups) are prepared once per pass, as the first selected submitter who still
has Edit access; when every selected submitter is refused, the scope's other submitters
are tried, then the benchmark owner for a shared scope. A worker credits only its
own deployment's observed work. The claim token prevents an old failure from
clearing a newer success. A mismatch leaves the work pending. Failures never
change an agent outcome or a frozen round.

An idle pass logs `human review idle` and compares nothing, so `human review shadow` appears
only on passes that were not idle. In it, `backlog=True` means raw work or an unfinished seed.
During that pass the first statement defers claims, so `picked=0` can precede
a nonempty batch after transfer. The worker tries successive pages through the
initial maximum request ID. Each page commits separately. A second shadow line
can show the combined pick after that pass. Check for `review request` deferrals and
`human review shadow expansion failed` if a backlog persists. A
`human review mark deferred` warning means the mark rolled back. The next finish
or reconcile can try again. Pending file retries remain until the round clears,
moves or disappears. See [ADR-0055](../adrs/adr-0055-pending-human-review-selection.md).

## Stored score projection (2026-10-20; in the writing transaction since 2026-10-22)

Statement triggers on `trials`, `trial_rewards`, `trial_criterion_results`,
`trial_metric_projections`, `job_submissions`, `jobs`, `tasks`,
`run_group_attempt_executions` and `cli_job_imports` append one `score_refresh_queue` row
per changed task family and job, stamped with the writing transaction's `txid_current()`;
a `tasks` change names no job, since it touches the whole family. Since 2026-10-28 the
reward map's inputs (`canonical_dataset_tasks`, `dataset_pipeline_runs`,
`dataset_pipeline_definitions`) queue the jobs that ran each member task or a fork made
from it, so a task joining a mapped dataset after it was graded is re-projected at once
(79 such memberships existed by then); a member nobody ran queues nothing. An UPDATE appends only
when a watched score or consumer input changed, so lease and progress writes add nothing.
The `trials` watch includes `cost_measurement_source`: a source-only correction queues
the same family and job, while an unchanged source queues nothing. A
`before_commit` listener on SQLAlchemy's `Session` (`ge_api/db/session.py`, calling
`project_on_commit` -> `project_pending`) flushes pending writes, reads the families
queued for `txid_current_if_assigned()` in one statement (matching none when no
transaction id is assigned), then projects those rows before the commit. Per family, in key order,
`lineage_jobs` walks the changed jobs' regrade, agent-retry and stored lineage, and
`project_family` inserts, updates or deletes only changed rows in those jobs'
`trial_outcomes`, `trial_grades`, `job_outcomes` and `trial_metric_values` under a
per-family advisory lock. A score-queue drain also advances one outcome timestamp per
affected job if its maximum did not already move, so public run evidence refreshes even
when its score is unchanged. The drain then deletes
the queue rows, along with any earlier rows left for the same family. A lock timeout,
deadlock or serialization failure is retried at once, up to three tries. Any other error
rolls back only the projection's savepoint, is logged with the family, and marks its rows
`failed_at` and `last_error`; the write still commits, readers show the family's scores
as stale, and the next commit touching that family retries them. There is no polling
loop, lease or code-version table (removed 2026-10-22), so a process on older code
affects only the scores of rows it writes itself. On production (read-only, warm,
2026-10-22) projecting one job's lineage took 0.39 to 0.64 s median, 0.10 to 0.18 s of it
in the database, against 3.1 to 4.5 s to recompute one of the largest families (44 to 46
trials); a savepoint release does not project, only the outer commit.

A transaction whose rows span more than one family commits without projecting when its
process can start the drain (2026-10-30). On 2026-10-30, Retry failed held an API request
for 494 s on 55 jobs and 356 s on 63, and other requests stalled behind it. The commit
now leaves those rows queued and, once committed, starts `ScoreDrainWorkflow`
(`start_score_drain`, `USE_EXISTING` with an `ask` signal, so every ask joins one run) on
`ge-scores.<deployment>`. The `score-worker` container serves only that queue: each
`score_drain_pass` projects one family per commit (`drain_queued`), and a change that
arrived during a pass runs one more. Pages read the waiting rows as updating
(`score_state.family_states`) until they leave, so a retried run group's scores can lag
its commit by the length of the drain. The result is the one `project_family` writes in a
commit. Three cases still project in the commit: one family, unless every row the commit
queued is `drain_only` (a reader-access trigger's, STA-316: share, member, publish, role and
hard delete; an older row of that family waiting from another commit does not count) or the
commit re-read a trace (`leave_to_drain`, below), a change that removes or hides data (`_removes`: a family-wide row a task's
change or delete queued, a gone or purged job, a private or draft job or an owner-only trial's,
or a job whose last trial went; a launch, which holds no trial, removes nothing), and a process with no starter, such
as a migration or a script. `ge users set-role` instead sets a starter that starts nothing,
so its rows wait through the commit, and runs `drain_queued` after it. A row an
insert queued (`queued_by_insert`, also set by a trigger's optional third argument, as a
benchmark publish's trigger sets it) removes nothing, so a dataset publish's new task rows,
one family each, wait for the drain; until 2026-11-06 they projected in the publish's
commit, which held one transaction open for hours and blocked that day's migration. The
API, the job worker and the dataset orchestrator on beast name a starter; only the score
worker, which is the drain, does not. A family that fails keeps its row, marked
stale, and no drain retries it until its next change or the next start.

The drain chooses a family again after each commit (`_next_family`, 2026-12-24): the family of
the oldest waiting row that is not a metric re-read, whenever it was queued, else the family of
the oldest re-read queued before the pass began. It takes all of that family's rows. A re-read
(`METRIC_REREAD`) is a `drain_only` row that names a job: a trace re-read, which
`project_pending` marks as its commit leaves it to the drain, first-token times, which the
gateway's call records and `queue_missing_ttft` queue, a team's stored seats, which the triggers on
`trial_team_members` queue (STA-1838, 2026-12-29), or seat metrics, which the triggers on
`trial_actor_metric_projections` queue (STA-1839, 2026-12-29). Since 2026-12-24 a re-read ends no run by
itself ([analyze-board](../architectures/analyze-board.md#run-ends)). An access trigger's `drain_only` rows
name no job, so they count as people's changes. A row still queued after its family's turn
(it failed, or a writer held it) is not taken again in that pass, and nothing of that outlives the
pass. A pass cut off at its 30 minutes restarts with whoever has waited longest. Until 2026-12-24
a pass went by family name, so it could restart at the first name again and again, and a person's
change over several families waited its turn among thousands of re-reads. The family already being
projected is not interrupted, and a steady stream of people's changes keeps re-reads waiting.

**Empty drains (STA-1558, 2026-12-24).** The score worker can run two passes at once, its start pass
and `score_drain_pass`, and both choose the same oldest family. One scores it. The other waits at
that family's task keys, finds its rows gone and logs a drain with `families=0`, `owners=0` and
about the same `total_ms`: a waiting connection, not work. Three changes were measured on a scratch
database and left out:

- A family per pass: the queue ended 8% sooner, but a new replication slot waited 3 to 4 times
  longer, because two writers were nearly always open.
- One pass at a time: over seven pairs of runs, queue time was 0.90 and slot wait 0.94 of main's on
  average, but better in only 4 and 3 of the 7, so not settled.
- A wait at the pass's end for a queue row a writer holds: a change on another family was scored
  after 19.0 s instead of 7.2 s.

Without that wait the drain runs again and again until the writer ends, about 16 empty passes a
second on scratch. That was not seen live: of 731 empty drains in 25 hours, no two under a second
fell in the same 10 s. A design that ends it must let a new change wake the waiting pass.

Before its
per-family loop the drain makes one pass over the whole queue in which `skip_unscored`
drops the rows of every family whose rows are all family-wide (a task insert or edit)
and that holds no trial, stored outcome or stored job row, so a publish of new tasks
projects nothing for them and marks their boards once for the whole set; a commit that
projects in place skips the same way, and a trial that lands later queues its own row. The pass try-locks each family's `score:` advisory lock (a held lock leaves that family to the projection), rechecks under it, and runs 500 families per transaction (`SWEEP_FAMILIES`); a Harbor job counts as scoreable.
No clock asks for the drain since PR 04a (2026-11-17), which removed the `score-drain-ask`
row. A start that joins a running drain signals it, so the drain runs one more pass even
when its last pass read the queue empty and its completion is in flight (the server
refuses that completion and the run replays with the ask). A failed start arms the
process's one retry of its start pass. That pass reads `queue_waits` and starts the
drain, and it runs again on a wait that starts at 1 s and doubles until a pass succeeds. Each process that names a starter asks
once at start while a change waits (`ask_waiting_beside`), after its start-up projection
when it serves scores. A pass out of its three tries no longer fails the drain: it waits
30 s, twice as long per failed pass in a row, ended by an ask (`wait_after_failure`, shared
with the Analyze rebuild), with the count carried through continue-as-new
(`failed_passes`, behind the `score-drain-asks-and-failed-pass-wait` patch, adopted per
pass by a run open across the release). A cancel during a pass ends the drain instead.
Each ask adds history events and spends no pass, so the drain continues as new at the
first pass after the server suggests it (`is_continue_as_new_suggested`, behind the same
patch), as the Analyze rebuild does; the next run opens with a pass, which answers an ask
pending at the hand-over.


Each row the projection inserts has a foreign key to a `trials` or `job_submissions` row.
The key check takes `FOR KEY SHARE` on that row, and only `FOR UPDATE` blocks it. So a
lock on a job or trial row is `.with_for_update(key_share=True)` (`FOR NO KEY UPDATE`),
which still makes every other writer wait. Until #1227 (2026-10-27) the worker's job locks
were `FOR UPDATE`. A grade's projection then waited on the worker's job, while the worker's
next UPDATE waited on the `comparison_source_versions` counter that the grade's
transaction held (the counter and its triggers were dropped on 2026-10-28), and Cloud SQL logged `deadlock detected` through launch bursts.
Retry-grading's trial lock made the same cycle through `trial_outcomes`.
`services/api/tests/test_row_lock_strength.py` reads the parent tables from the
stored-score tables' own foreign keys and fails on any `FOR UPDATE` of their rows outside
`KEEPS_FOR_UPDATE`. That list is empty, since no site deletes a job or trial row or
changes its key columns.

Every queue row, failed ones too, is projected once each time the process serving
`scores` starts (`project_queued`, one family per commit; it logs how many families it projected and
how many still fail, and how many stored leaderboard pages it backfilled: the pass
marks each benchmark holding a board stored before pages, `backfill_stored_pages`).
Since 2026-12-24 the pass runs in two halves. `_repair_stored` goes first: it stores missing
board inputs, marks every dataset for the round registry, corrects publication and member
counts, marks each board stored in an older form and stores missing totals. That took 53 s on
2026-12-24, 49 s of it in `backfill_task_totals`, which since then leaves out an owner with
no attempt to store ([analyze-board](../architectures/analyze-board.md)). `_project_queued`
then queues the families its checks find stale and projects the queue, which can take hours; a
start that a release stops there has done its repairs. A half
that fails logs `<half> failed type=…`, retries alone (`retry_beside`) and does not stop the
other, so the repairs' retry can run beside the queue, as the repairs do beside the score
drain. When the worker stops it logs the failure once more as the whole pass's, `score worker
start pass failed type=…`, whichever half it was. A repair that reads a family still waiting in the queue stores the figures a live read
gives at that moment; the family's own projection then rewrites its totals and marks its
boards and datasets again.
Three of its queue steps (`queue_stale_sentinels`, `queue_unstarted_receipts`,
`queue_lineage_retained`) queue each family in its own transaction, as `--requeue` does,
whose commit projects it; on 2026-11-03 one transaction holding 70 families ran 7 minutes.
Two more start-up passes, `queue_missing_ttft` and `queue_published_nonpublic_benchmarks`, queue
many families in one commit. That commit sets `STARTUP_DEFER_KEY` and projects none of them unless
one of its rows removes or hides data (`_removes`), and `_project_families`, later in the same run,
takes them one family per commit. On 2026-12-17 the second pass, before it set the key, held one
transaction for about 112 minutes over 513 families; a transaction open that long can stop a
release that changes Zero.
The pass marks Analyze boards and rebuilds none, and a family's queue rows leave in that
family's commit, so a pass a shutdown stops projects the rest at the next start: a migration's changes, writes an older release made between Migrate
and Deploy, and failed projections, which a release with a fix then projects. The
2026-10-22 migration carries each family the old loop marked failed into the queue, still
failed, so it reads as stale until that pass. `ge-ingest score-projection-check [--family ORG/NAME]` compares every
stored field with a fresh projection and skips families with queue rows (a migration's
leftovers or a failed projection); it exits 1 on any difference or any skipped family.
A `--family` that names no task is refused with exit 2 rather than reported clean. It reads
each family in its own transaction, so a migration waits on one family's read rather than the
whole check (2026-11-15: one 30-minute transaction stalled a migration and site reads). A
change to what the projector reads or writes (its code, `TOOL_CLASSES`, `SHELL_TOOLS`,
`COMMAND_CLASSES` or the metric registry) needs a re-projection: `--requeue` queues each
family in its own transaction, whose commit projects it, or the migration that adds a
column queues them for the start-up pass. The outgoing release still serves between
Migrate and Deploy, and a commit it makes for a seeded family projects that family with
its own code and deletes the seeded row, so after a Deploy whose migration seeds the queue,
run `score-projection-check` and `--requeue --family` each family it names. The runs table, every leaderboard and the
round registry sweep read these tables; the drain marks each dataset of every family it
projects or skips for the sweep, and a dataset's publish marks itself; the sweep registers
only marked datasets, and the commit that marks asks for the sweep's next pass. Round
membership also turns on
visibility inputs (task publicity and state, `owner_only`, drafts), and each queues its family:
the `tasks` triggers watch `visibility` and `state` and the `trials` triggers `owner_only`
since 20261027, a job's `owner_only` is set before its first trial, and a draft's runs leave
a round through `purged_at`. The projection reads each retry root job's
first finish once per job instead of once per trial: a 5,000-trial job's projection test
went from 16.8 s to 7.3 s, and a 40-trial job's root ordering from 1,600 joined rows to
40. A whole-family read turns off nested loops for its one statement
(`enable_nestloop`, restored after): its lineage CTEs have no index, and when the
statistics still say a table is near empty (a big new family before autovacuum analyzes)
the planner nested those CTE scans and the 5,000-trial projection never finished. A
lineage read keeps nested loops on, since it starts from a few indexed trials. No test
checks the family read's `enable_nestloop` now. #1458 (2026-11-04) dropped the 5,000-trial
test that did. A test database has no planner statistics by design (#2275), so
`seed_board_evidence` runs `ANALYZE` on `EVIDENCE_TABLES`, the five tables the projection
reads, before it drains the score queue (2026-11-19: seeding 14,850 runs with retry chains
took 354 s without it and 109 s with it).

The same pass writes `trial_metric_values` (2026-10-20, one row per trial and metric
key: a float and a `complete` flag), from the registry in `ge_api/services/metric_registry.py`.
Statement triggers on `trial_metric_projections` and `trial_criterion_results` join the
sources above, so a trace projection or a criterion regrade landing after the projector
ran re-queues its family. Those on `trial_actor_metric_projections` (STA-1839, 2026-12-29) watch every column but
the three first-token ones, which the drain itself writes. Scores, snapshots and direct viewer reads use the same
[trace compatibility rule](../adrs/adr-0035-gateway-ttft-read-time-attribution.md#extractor-upgrades).
The saver still requires the current extractor. A metric a trial did not record has no row.
`score-projection-check` compares these rows too, and
prints `unknown_tool harness=… name=… trials=N` for every tool name in a stored trace that
`TOOL_CLASSES` (`trace_tool_metrics.py`) has no row for. Such a tool counts as `other`;
the listing is a data gap and does not change the exit code. The worker that serves `finish` also
runs one `refresh_stale_metrics` pass (`trace_metrics_refresh.py`) per start, re-reading every saved trace that is
stale or from an older `EXTRACTOR_VERSION` (`stored_only`; a trace that never saved is
left to cold reads and the backfill CLI) through the same saver `trace-metrics-backfill`
uses (8 at a time). Each save, and a page's own read of a trace (`read_metrics`), leaves its score
rows for the score drain (`leave_to_drain`), which projects a family once for all its trials saved by
then. Until 2026-12-24 each save projected in its own commit: 148 saves in 48 minutes spent 85% of
the time the 8 had there, 64 s at the median and 406 s at most. The save at a run's finish still
projects in its commit, as does the backfill CLI, which names no starter. An empty local read of a finished trial with a stale projection
marks it `files_not_on_host` when its output path is absent and it names no stored tree
(`trace_metrics_missing_output.py` holds the marker, its checks and the filter that skips it).
The mark makes later starts and the backfill skip that row until the revision or
extractor version changes or a shipped phase tree is recorded. A cold read can still
fill it if the files become readable. The marker
update triggers one refresh of the trial's task family for its job, through
the existing score projection queue. The worker and backfill also skip a
[`no_trace` marker](../architectures/run-submission.md#where-run-files-live-2026-10-05-710)
at the current revision and extractor version. A direct read or save checks the tree
digests too. A read that stores nothing leaves the trace stale
for the next start. This includes unreadable sources, partial traces (counted as
`available`) and a regrade during the read (counted as `pending`). The pass logs
`trace metrics refresh unsaved trial=… run=… tree=…` for each one, where `tree` is the tree
it read: `stored` (a tree read from storage: the run's shipped phase tree, or a CLI import's
snapshot in the default store), `local` (this host's tree, read when no stored tree was
opened, whether or not the directory exists) or `none` (no tree was found). The same worker also runs one
`refresh_stale_records` pass per start, finishing trial record copies left unfinished and
redoing those a regrade, a new `RECORD_VERSION` or `SCRUB_VERSION`, or a historical `refused`
mark (STA-115, 2026-12-01) moved past (`stored_only`;
a trial never copied waits for `trial-records-backfill`), 2 at a time (`COPY_CONCURRENCY`).
Since 2026-12-01 (STA-115), missing or revoked credentials no longer mark rows `refused`;
only a genuine vault or database outage leaves a copy under `unavailable` for retry on the
next start (`okf/architectures/run-submission.md`).
A deploy that bumps either version re-copies every recorded trial on the next start, and
readers use the files until each copy is done. Until 2026-12-24 both passes ran in the control
worker. Both parse a trial's files under the Python lock, so they start where no workflow waits for
it. `job_terminalize` shares that process, so a job's end can take longer while a re-read runs. A
deployment that serves no `finish` queue runs neither pass.
The control worker runs one `ask_unsourced_listings`
pass per start, asking a pass of each public listing missing a part's digest or stored
under an older shape (`okf/datasets/custom-benchmarks.md`); it runs here rather than in the
score queue's `project_queued`, since a release stops the old control worker before
starting the new one, so the asked pass runs on the release that asked it. It logs
`asked unsourced listing passes listings=N`, or `unsourced listing ask failed type=…;
retrying in Ns` and serves on, asking again after 5, 10, 20, then every 30 seconds until an
ask succeeds or the worker stops.
Every job worker, of every scope, also re-keys recent trials once as
it starts (`completed_rounds.rekey_recent_trials`, 2026-11-27): trials finished in the
last day whose stored digest came from an older release's digest rule move to the key
this release gives, with their campaigns and logged effort levels
(`okf/architectures/run-outcome-classification.md`). It logs
`re-keyed recent trials read=N moved=N ms=N`, or `recent trial re-key failed type=…; retrying
in Ns` and serves on, retrying on the same 5, 10, 20, then 30 second schedule.
The score worker does not re-key: it keys no trial, and it sets no score drain starter, so
its commit would project every moved family while holding the re-key's lock.
The migration widens the `trials` UPDATE trigger to watch `agent_name` and
`artifacts_digest`, and the `job_submissions` one to watch `output_dir`, since tool
classes and a trace's revision read them. Every `trials` trigger also queues each family
sharing the changed trial's job, since a job's trial count decides whether its job-wide
gateway usage counts as one trial's own. An agent with no `TOOL_CLASSES` rows stores no
tool-class shares, and a shell call counts as a read or search only when every program
in it only reads or searches and nothing redirects into a file (`shell_classes` in the
trace projection). This holds for every harness with `TOOL_CLASSES` rows. `command_words`
reads one command at a time, and text it does not know keeps the call a run: a substitution, a
heredoc, a lone `&`, `$'…'` or an open quote. So does a flag in `_WRITING_FLAGS`
(`find -delete`, `fd -x`, `less -o`), a word that starts with `-` between a launcher and its
program (`env -S rm cat`, `time -o FILE cat`), and a word after `done`, `fi`, `esac` or `}`.
A line with an unquoted parenthesis, or with a `$` outside single quotes that is not escaped, is
a run.

A `sed` is a read in one shape: `-n`, `--quiet` or `--silent` first, then the script, then only
words that do not start with `-`. The script needs a `p`, `P` or `l` at line or `/regex/` addresses, and
`q` may stand beside it. Any other spelling (`-e`, `-ne`, `-E`, `--`) or command (`=`, `s/a/b/p`,
`{p}`, `\cREc`, an address holding a `;` or a variable) stays a run.

Every program's words are judged as written, before the shell expands them. A brace or a glob that
turns into a flag is not seen: `sed -n 1p {-i,FILE}`, or `sed -n 1p *` beside a file named `-i`,
edits files and still counts as a read.

Since 2026-10-21 (`EXTRACTOR_VERSION` 6) the trace projection also keeps facts it used
to drop. Each one's source is a data row, so the next harness is a row:

- **`skills` and `mcp_servers`, by name.** These come from one argument of a dispatcher
  (`IDENTITY_ARGUMENTS`: Claude Code `Skill.skill`, OpenCode `skill.name`, Antigravity `call_mcp_tool.ServerName`,
  Grok Build's `use_tool.tool_name` and Hermes's `tool_call.name`, each read through
  its MCP naming),
  from a harness's MCP tool names (`MCP_TOOL_NAMES`: Claude Code, Hermes and Codex
  `mcp__server__tool`, Goose, Grok Build and Cline `server__tool`), or from a call that opens
  `<name>/SKILL.md`, in any folder: a tool whose `TOOL_CLASSES` row says `read` with an argument that ends in that
  path, or a shell line that prints it (a line
  Tool mix calls a read, such as `cat`, `head` or `sed -n '1,200p' FILE`). A path that gives the folder no name
  (`./SKILL.md`, `$DIR/SKILL.md`) counts none. Two things are read more kindly here than
  in Tool mix: a variable that begins an argument's path, `cat $HOME/…`, and the line numbers a code-mode script fills
  in, `sed -n '${a},${b}p' FILE`. Listing, searching, writing, staging or moving the file is not a load. Since version
  10 neither is any other `sed` (`-n -e 1,20p`, `--posix`, `s/a/b/p`, a script that writes), a read behind a launcher's
  option (`env -u PAGER cat`), in parentheses or beside any other variable, `HOME=$HOME/… cat x` included.
  A model-written name longer than the key limit is shortened (`label_key`) and never refuses the
  projection.
  `skill_calls` and `skills_used` have a value when the trace holds a skill, for any harness. A trace that holds none
  is 0 only when a load would have shown (`reports_skills`): the harness has a skill tool in `IDENTITY_ARGUMENTS`, or
  its CLI row in `pinned_clis.toml` has a `skills_dir` and its tools have `TOOL_CLASSES` rows. That is Claude Code,
  Codex, Antigravity, Grok Build and OpenCode; any other harness stays unknown, such as Pi, whose tools have no rows.
  Until STA-1515 (2026-12-24) only a shell read under a folder named `skills/` counted, and only Claude Code and
  Codex had a value. On production all 59 sampled Grok Build and Antigravity trials that stored no skill had opened
  one with their file-read tool, some of them in `/opt/review-skills`. `EXTRACTOR_VERSION` stayed 11: a projection now
  carries `skill_reads`, and one without it keeps its values but reads an empty `skills` as unknown. The start pass
  (`trials_missing_metrics`) re-reads each stored trace that lacks it once, through the same drain; a page's own read
  serves such a trace as stored. A trace whose output path is gone and that names no stored tree keeps its figures with
  `skill_reads` false, so no later start looks for it; one that cannot be read for another reason is tried again.
- **`tool_errors`.** Counted from each harness's result flag (`RESULT_ERROR_FIELDS`:
  Claude Code `tool_result_is_error`, Antigravity `status=ERROR`, and the MCP `isError`
  that Cline and OpenHands put last in a result's JSON content, read from the tail without
  decoding the body); a JSON-string
  `observation` is decoded first, within the combiner's structure budget
  (`MAX_TRAJECTORY_STRUCTURE`), and one over it refuses the projection. Results are read
  only for a harness with a `RESULT_ERROR_FIELDS` row, and a call whose result never
  arrived counts as eligible but unrecorded, so the count is not complete. Claude Code leaves
  the flag off successful Read, Write and Skill results, so every one of its results
  counts as recorded. The native-transcript fallback (`IncrementalClaudeCodeProjector`)
  writes the same flag from each tool_result's `is_error`, and marks the placeholder
  it writes for a call whose result never arrived (`tool_result_missing`), which counts
  as unrecorded. An Antigravity result
  without a status is unrecorded, and `covered` counts only results that have one.
- **`reasoning_tokens` and `cache_write_tokens`.** A sealed total in
  `final_metrics.extra` wins (`FINAL_TOKEN_EXTRAS`: Grok Build, mini-swe-agent and
  Codex's `reasoning_output_tokens`), summed
  over a multi-step trial's source trajectories when every one sealed it;
  otherwise the turns' `metrics.extra` paths are summed (`STEP_TOKEN_EXTRAS`, including
  Qwen's `thoughts_tokens` and mini-swe-agent's `prompt_tokens_details.cache_write_tokens`
  and `completion_tokens_details.reasoning_tokens`). Before `EXTRACTOR_VERSION` 8
  (2026-11-20) the extractor did not read that last path, so a mini-swe-agent trace without
  its sealed total stored no reasoning count and no per-turn counts. The first
  `refresh_stale_metrics` pass after the deploy re-reads each stored trace once.
  Reading that path bumped the version, while the usage fold below kept 7, because the
  stored count was None, a wrong value, and the principal named missing thinking tokens as
  a defect. The bump
  marks every stored projection stale, so that pass re-extracts all of them, not only
  mini-swe-agent's. `EXTRACTOR_VERSION` 10 (STA-1239) counts a shell line whose `|` or `>`
  sits inside quotes, and a `sed -n SCRIPT FILE` that only prints, as a search or read instead of a
  run, and a `case` branch, `fd -x` bundle or `less -o` that writes as a run;
  the same pass re-extracts every stored projection for that too. `EXTRACTOR_VERSION` 11 (STA-966)
  also opens each trial's saved session files (`session_ttft.py`; Codex, Claude Code, Grok Build and
  Antigravity) and stores `ttft_p50_ms` and `ttft_p90_ms` with the calls timed and made. The pass
  that follows the deploy therefore reads more: about 56 GB of sessions beside about 33 GB of traces
  for the 14,975 projections stored on 2026-12-23, scaled up from the file sizes of 96 trials. Its
  length is not measured. On 2026-12-24 one board rebuilt after the deploy still showed turns for
  164 of its 166 tasks with none of its 184 trials re-read. Before STA-1538, rescoring a lineage
  or task family dropped the older trace values of trials it covered until their next successful read.
  A store outage while a session is read fails that trial's read, so the next start tries again;
  a corrupt or missing file, or one over 64 MB, stores the projection without the two measures.
  The trial page's transcript code (`web/src/lib/atif.ts`) reads the same step paths and sealed keys. A
  native transcript GE folds into steps (`universal_projection._metrics`) records a usage
  field that names reasoning (`thinking_tokens` from antigravity-cli, `reasoning` from pi and
  OpenCode, `thoughts`) and no input, output or cache word as the step's
  `metrics.extra.reasoning_tokens`, beside the completion and never added to it (antigravity-cli
  and pi report it inside their output tokens); a sealed trace of one step, or none, reads it
  from there. A sealed multi-step trace is read as Harbor wrote it; since harbor-patches#102
  (pin `7f93db4f`), Harbor's `antigravity_cli` stream conversion carries optional `thinking_tokens`
  and seals `final_metrics.extra["total_reasoning_tokens"]` when present, so `sealed_total()`
  reports it alongside single-step traces.
- **A usage with no content.** The fold (`UniversalProjector._flush`) puts a usage on an
  agent step of its own, with an empty message and `llm_call_count` 1, when no content
  (message, reasoning, call or result) is pending at flush, for every harness in
  `HARNESS_SHAPES` and the heuristic lift: antigravity-cli's first response is the one
  in the retained fixtures. Every usage then reaches a step, and a usage-only step counts
  as a turn. The counters summed over the steps equal the run's `total_tokens`, except in
  a turn with content that reports two usages, whose step keeps only the later one
  (below). Every usage is a call, whatever its counts equal to: two responses that report
  the same counts, or one whose counts are the sum of the calls before it, each get a step
  and each count. A usage that arrives while an earlier one still waits with no content
  (`_apply`) flushes that one first, so two usage-only events before a boundary are two
  steps; a turn that has content keeps the later of two usages on its one step, as it did
  before. The one summary is declared in the registry: the cline-cli row reads each
  `usage` event as a call, drops its `total…` keys (`cumulative="total"`, run totals so
  far), and does not read
  `run_result.usage`, the sum of those events. Before
  2026-11-16 a usage with no content was dropped from the steps and only the run total
  kept it, and Cline's per-call events were not read. `EXTRACTOR_VERSION` stays 7,
  so a trace stored earlier keeps its sums until a re-extraction; one never saved folds
  with the rule on its first read. A usage that has no step yet counts as pending
  (`has_pending`), so the live tail does not commit past its event. At the end of the file
  `flush_idle` shows a whole turn but holds a usage with no content, because Cline writes
  a call's `usage` before its reasoning and call. The held usage joins the content that
  follows, or gets its own step at the next usage, at prose, or when a fold finalizes. A
  poll that reads no new line keeps holding it, since a drain polls again after any
  progress. Once verifier output exists the agent phase is over: when the agent tail still
  holds read lines (`holds_pending`), the publisher makes one final agent poll
  (`final=True`) that folds them as the stored fold does (a held usage, or a turn with an
  unanswered call or a delta in flight), and the next poll hands off to the verifier.
  The phase also ends with no verifier output, when a trial is cancelled or fails or
  Harbor exits: `TrialWatcher.reconcile_job` drains with `final=True` before
  `publish_terminal` seals (worker and image-build runs), and `VmLivePublication.finish`
  ticks with `final=True` before its last push (GCP Batch). The agent poll of that drain
  that reads to the end of the file folds everything held, even when it is the first
  poll of the trial, so a usage, a turn with a delta in flight or an unanswered call
  keeps its steps and its tokens in the total. A last record with no end yet, from a run
  stopped mid-write, does not hold either fold back: once every byte is read the fold
  takes it as it stands, as the stored fold (`_fold_stream`) feeds it like any line, so
  the live steps equal the stored ones. When the file ends inside a character, the live
  fold drops that character (`decode_final_record`) and seals the records before it; any
  other byte that is not UTF-8 still fails the fold. The stored projected transcript
  (`_fold_stream`) still refuses such a log whole and shows the raw view, so for that log
  the live trace has steps the stored view lacks.
  A live poll that is not final shows a last line with no end yet only when
  `_final_record_complete` counts it as complete. A prose or banner line, which can never
  be a JSON record in flight, counts unless it is valid UTF-8 that ends inside a character.
  Such a line waits for the agent's next write, so the poll publishes what it would without
  that line and the stream stays RUNNING. A byte that is not UTF-8 anywhere in the line
  still marks the stream DEGRADED on that poll. Until 2026-11-17 a poll ending inside a
  character raised `TailLimitError`, published nothing and marked the stream DEGRADED
  (#2154).
  Until 2026-11-17 `flush_idle` gave that usage its own step at once, so a poll ending
  between a Cline call's usage and its call showed one more step and call than the stored
  fold, and the hand-off dropped whatever the tail still held. A turn with content can
  still split live: when `flush_idle` shows the turn before the boundary event that
  carries its usage (opencode's `step_finish`, antigravity's `DONE`), that usage gets a
  step of its own. The live trace then has one more step than the stored fold, which keeps
  the turn and its usage on one step. The live total follows that cursor: `snapshot`
  publishes `committed_tokens`, the run total less the usage counted since the last flush.
  The total saved beside a cursor held before a pending turn or usage therefore leaves
  that usage out, and a restart that replays it counts it once.
  The universal projector prices the committed usage. It carries earlier costs
  separately so a partial call cannot borrow counters from a priced call.
  When a file is replaced, the projector keeps the token total and carries
  the cost of the committed usage. If that usage cannot be priced, the total
  cost stays unknown even if the new file supplies the missing counters or model.
  The checkpoint keeps the model at the cursor separately from the model
  that priced the last usage, so a restart after Antigravity's `init` preserves
  the model for the pending response.
  A finished fold flushes everything first, so its total counts every usage. The step
  does not change the message an antigravity `result.response` replay is trimmed against.
  The web viewer
  (`transcriptFromAtifView`) builds rows from message, reasoning, calls and results, and
  skips a step with none when it picks the last agent step, so a closing usage step does
  not turn the answer before it into a `think` row.
- **`stop_reasons` and `models`.** Counted per agent turn, and each `trace_steps` row
  also carries its `model` and timestamp (`at`). A turn naming no model takes the
  trajectory's `agent.model_name`. `truncated_turns` and `models_used` are complete
  only when every turn recorded a stop reason or a model.

MCP tool names are matched on the same unpacked calls as tool mix (`_entries`), so the
`tools.mcp__server__tool(...)` calls Codex makes inside an `exec` script count. Before
`EXTRACTOR_VERSION` 7 (2026-11-01) only top-level names were read, so every Codex trial
stored no MCP servers (trial 43437e1f called 4 servers from its scripts and stored none).
Codex has a `CODE_MODE_MCP` row: its MCP servers are named only in the scripts `exec` runs,
since an MCP tool called outside one is stored under its bare name (`read_document`, say, for a
server named `files`), which names no server. A trace that ran no script therefore counts 0
MCP calls when it called no tool or only tools with a Codex row in `TOOL_CLASSES`, and stays
unknown when it called any other (STA-1306), so a new Codex tool needs its row there. Since
2026-12-22 (STA-1232) its `tool_calls` and `mcp_calls` count each call a script writes once, as
Tools called does: a floor where the script loops, as 74 of 200 sampled scripts that call an MCP tool do
(`files.map(...)` runs one written call once per file). No other argument text is kept. OpenCode MCP calls stay unattributed: OpenCode joins
server and tool with a single `_`.
In a sample of 8 prod traces per harness, Codex recorded no tool failure (all 4,899
calls had status `completed`), Grok Build had no per-turn tokens or timestamps, and no
harness filled `agent.tool_definitions`. The
registry turns these into `tool_errors`, `tool_error_rate`, `truncated_turns`,
`reasoning_tokens`, `cache_write_tokens`, `skill_calls`, `skills_used`, `mcp_calls`,
`mcp_servers_used` and `models_used`.


## Stall watchdog (2026-10-18)

`run()` in `ge_worker/main.py` wraps the worker in `ge_worker/watchdog.py`'s `LoopWatchdog`. A loop task stamps the time every tenth of `activity_heartbeat_seconds` (120 s by default), and a daemon thread checks the stamp. When the loop has been silent longer than that, the point at which Temporal already counts this process's activities lost, the thread logs CRITICAL `worker stalled: event loop silent for Ns`, writes every thread's stack to stderr with `faulthandler`, and exits 70. Compose's `restart: unless-stopped` starts a fresh worker, and the CRITICAL line reaches the production alert (`okf/runbooks/main-vm.md`, Alerts). The watchdog acts only on a silence that long: Temporal's `TMPRL1101` workflow deadlock (an activation not done within 2 s) arrives as an ERROR line instead, and the next section covers its usual cause. An exception escaping `main()` other than the fail-fast and restart faults is logged at CRITICAL as `worker crashed` before the process exits. A `worker crashed: unexpected connection_lost()` line right after a release came from a dropped listener UNLISTEN or from closing a dropped listener or control-lease connection during shutdown; UNLISTEN failure logs WARNING while closing proceeds, and a failed `close()` on the listener (including `_connect()` cleanup) or control lease (release and acquire cleanup) logs WARNING and terminates the connection.

`run()` also starts `ge_core.process_logging.start_cpu_line`, a daemon thread that logs the process's CPU share each minute for the dashboard's CPU by process chart ([dashboard](main-vm.md#dashboard)). Being a thread, it keeps reporting while the loop is stalled.

## Workflow sandbox (2026-10-19)

Every Temporal Worker (the three in `ge_worker/main.py`, and the orchestrator's in `ge_orchestrator/main.py` and `runner_main.py`) runs its workflows with `WORKFLOW_RUNNER` from `ge_api/temporal_client.py`, a `SandboxedWorkflowRunner` that passes `ge_core` and the pydantic packages through. The sandbox builds each new run on the event loop and re-imports what the workflow module imports; the `ge_worker` package imports `ge_core.config`, so that was about 80 ms per run, and several housekeeping runs starting in the same second held the loop past the 2 s timer of an activation already running (issue #1075: 106 `TMPRL1101` in the 7 days to 2026-10-19, 46 of 55 identified runs `HousekeepingWorkflow`). Passed through, a run's preparation is about 10 ms; the workflow modules under `ge_worker.workflows` are still re-imported per run.
The 2026-11-14 `TMPRL1101` lines behind the "GE error log lines" alert come mostly from cold-worker replays of long `JobWorkflow` histories after each release (412 of 414 had no workflow frame on the stack; the fix is `JobWorkflow` continuing as new, PR 1904).
The 2026-11-20 `TMPRL1101` deadlocks on `AnalyzeBoardRebuildWorkflow`, `JobDispatcherWorkflow` and `ReconcileWorkflow` came with rebuild workflow tasks of 5 to 10 s at events 3187 to 4192 (about 316 to 395 KB), and the reconcile run at event 1577 (about 217 KB). The cause is not proven: the same process runs rebuild passes of several minutes beside those tasks, and a long history is the only measured factor. The rebuild workflow now continues as new past `HISTORY_BOUND` (1,000 events), and `ReconcileWorkflow` past 40 ticks (`iterations_per_run`, from 180; a running loop adopts a lower count on its next tick), so each run is capped by its bound; the bound is in [temporal-orchestration](../architectures/temporal-orchestration.md), and `test_analyze_rebuild.py` checks a run's chain stays under it.
Every new run also re-imported `pydantic_settings` and `dotenv` through `ge_worker/__init__.py`, which imports `ge_worker.settings`; the list now adds `ge_worker.settings`, `pydantic_settings` and `dotenv` to `ge_core`, `pydantic`, `pydantic_core`, `annotated_types`, `typing_inspection` and `typing_extensions`.
That is complementary, not the cause: on a 31-event `JobWorkflow` run a cold replay measured 36.1 ms with the old list and 15.7 ms with the new one, in PR 1873's measurement under heavy load.
`ge_worker.settings` alone keeps `pydantic_settings` and `dotenv` out of a run's sandbox, so the two libraries are listed for the library rule below.
This note does not say the alert's lines are gone: the effect on production is judged from the alert and worker logs after the change ships, not from the tests.
`services/worker/tests/test_workflow_sandbox.py` checks every worker scope that runs workflows gets the runner (the finish worker runs none, by design), that a new run reuses `ge_core` and the passed-through libraries from the process instead of re-importing them while still isolating workflow modules, and that a run holds no copy of `pydantic_settings`, `dotenv` or `ge_worker.settings` that differs from the process's; `services/orchestrator/tests/test_runner_worker_roles.py` checks both orchestrator entrypoints.
A library or settings module a workflow's package imports at module level, such as `ge_worker/__init__.py`'s chain, is added to that list.

The `TMPRL1101` lines of 2026-11-07 to 2026-11-14 came from replays rather than imports: 414 in 7 days, every workflow type, and 412 of them with no workflow frame on the stack, meaning the run was not executing when its 2 s ran out. The worker process sat near one full core in those minutes. Each release restarts the worker and empties its workflow cache (189 starts in those 7 days), and the waiting jobs are woken within minutes of a start, so every queued `JobWorkflow` replayed its whole history at once on one interpreter: on a laptop, a cold replay of that 1,053-event production history took 0.26 s, and 50 of them took 10.5 s. Workflow tasks then outlived their 10 s timeout and were redone. `JobWorkflow` now continues as new when a wait ends ([temporal-orchestration](../architectures/temporal-orchestration.md)), so a replay covers one wait. `test_job_workflow_continue_decisions.py` checks wait patch decisions and the continued input with mocks, and replays `tests/data/job_workflow_continue_after_wait_history.json`. The removed regression suite also checked history length after wakes and an upgrade across an open run; those behaviors are not covered by the replacement. On 2026-11-20 the same logger failed on three runs at about 1,350 to 4,200 events, so the Analyze rebuild run now hands over past 1,000 events (`HISTORY_BOUND`) and the reconcile loop runs 40 iterations per run (about 560 events) instead of 180; the root cause is not proven, and the alert may still fire on a cold-worker replay.

The `TMPRL1101` lines of 2026-12-24 came with the start-up trace re-read, which then ran in the main worker beside the workflows. The release live at 02:03 UTC stopped each save from projecting scores in its own commit, the wait that had held the pass back. The process's median CPU went from 51% of a core (22:00 to 02:00 UTC) to 106%; at 02:20 UTC it was 116% with no dataset rebuild running. By 07:35 UTC the logs held 263 such lines, none with a workflow frame, against at most 50 on any day from 15 to 23 December. The two re-read passes now start in the worker that serves `finish`, which runs no workflow. Whether the lines stop is read from production's logs after the release, not from the tests.

The `child exception was never retrieved` ERROR line from `temporalio.worker._workflow_instance` (about 100 lines from 2026-11-08 to 2026-11-15) came from `ReconcileWorkflow` dropping each housekeeping child's handle, so a failed child's result was never read. Each handle now gets a done callback that reads its exception and logs a failure delivered while the parent run is open at WARNING, without another asyncio task. It ignores both asyncio task cancellation and Temporal child cancellation (`ChildWorkflowError` caused by `CancelledError`), so an expected cancellation logs no failure warning. An abandoned child that fails after the parent continues as new does not deliver that failure to the closed run or carry into the new one ([Temporal child workflows](https://docs.temporal.io/child-workflows)), so the old parent logs no warning for it. The local-server regression in `test_reconcile_workflow.py` checks that boundary and that fast rows continue; it characterizes existing Temporal behavior and passes without the callback too. This does not claim the alert's other lines are gone; their effect on production is judged from the alert and worker logs after the change ships.

### Startup retry drain observation

A control worker logs `automatic retry startup drain complete` when its start drain
finishes. The line carries source decisions, `held_retried` (held sources a waiting call
later decided), batch count and elapsed seconds. On service shutdown, tracked live-preview
waits are cancelled; a worker durability test covers a wait parked on a live job.
`automatic retry startup progress_past_held` counts sources processed while others are held.
`orphan reconcile complete` reports each deployment's total released and terminal retry
candidates seen and released. Since ticket 2272-polling-findings (2026-11-19), held sources
wait in Postgres and log nothing while they wait. Each waiting call names up to a batch's
source limit of them. A lock wait past its 2 s `lock_timeout` is a batch failure. That backoff also
returns deferred sources to the next batch, then a skip-locked batch decides the
sources whose locks freed and holds the rest. Batch
failures wait on the existing worker backoff, and once those waits reach the job step's
maximum retry interval the next failure logs ERROR. A GCP Batch source whose retained
evidence is temporarily unreachable, or whose stored identity changed during its read, remains
undecided while healthy sources from any lane are drained; `automatic retry deferred` names
each such source and its cause, and `automatic retry backing off` reports the deferred
count and retry delay.
The drain then retries the deferred sources on the same failure backoff. The backoff resets
only after a call that leaves no source held or deferred, so the drain reaches ERROR when one
lock or evidence outage persists;
repeated unexpected drain-task deaths
escalate likewise. Those logs require a failure to recur; a task stuck inside an operation
produces no new log until that operation returns. ERROR log severity is visible in Cloud Logging.

During the first 24 hours after release, inspect these logs and run this read-only query
on the deployment's database, replacing `:deployment` with the deployment name:

```sql
SELECT DISTINCT j.job_id, j.finished_at, j.failure_reason, j.failure_stage
FROM job_submissions AS j
JOIN run_group_attempt_current_executions AS c ON c.job_id = j.job_id
JOIN run_group_attempt_executions AS e
  ON e.slot_id = c.slot_id AND e.attempt_number = c.attempt_number AND e.job_id = c.job_id
WHERE j.deployment = :deployment AND j.status = 'failed'
  AND j.cancel_requested_at IS NULL AND j.failure_retryable IS TRUE
  AND e.automatic_retry_decision IS NULL
  AND j.finished_at < now() - interval '5 minutes'
ORDER BY j.finished_at, j.job_id;
```

This is a diagnostic superset: compare each reason and stage with
`_RETAINED_SYSTEM_FAILURES` in `run_group_retries.py` before treating it as due.
Rows without `finished_at` are omitted, and a held live finish can still be retrying;
check its workflow before concluding the startup drain is stalled. The query is an
operator-initiated snapshot, not an automatic alert.
