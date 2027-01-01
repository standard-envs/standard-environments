---
type: architecture
title: "Temporal and Worker Orchestration"
description: "Evaluation jobs, the job dispatcher, the housekeeping reconcile loop and dataset workflows all run on one self-hosted Temporal server."
resource: "services/worker/src/ge_worker/workflows/job_workflow.py"
tags:
  - architecture
  - temporal
  - workflows
  - orchestration
  - distributed-systems
  - retry-policy
timestamp: "2026-10-12T11:52:40.538176+00:00"
status: stable
sources:
  - "okf/architectures/dataset-loading-pipeline.md"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - "okf/architectures/run-submission.md"
verified:
  - by: "codex/harbor-analyze-history"
    at: "2026-10-12T13:49:51.873267+00:00"
    status: unknown
    method: "Dependency-only: searched analysis, trial_analyze, wrapper and local-lane passages. Harbor analysis keeps the existing job workflow and extends terminal recording to cancellation; the remainder was not re-read."
  - by: "codex/benchmark-grading-request-budget"
    at: "2026-10-12T15:46:01Z"
    details: "Grading reads share report and companion byte/count limits with bounded companion concurrency; native task views hide undeclared weights."
    method: "Dependency-only: searched grading, artifact and output references against the request budget and related note diffs; no full pipeline, workflow or hosted execution audit."
    status: unknown
  - by: "codex/benchmark-grading-catalog-review"
    at: "2026-10-12T15:37:00Z"
    details: "Dataset-loading gains a dependency-only note for grading-only artifact discovery."
    method: "Dependency-only: searched grading and artifact passages and compared the dataset-loading note diff; workflows and the rest of this note were not re-verified."
    status: unknown
  - by: "codex/benchmark-grading-manifest-review"
    at: "2026-10-12T15:08:00Z"
    details: "Dataset-loading documents one authorized manifest read for all grading companions and retained previews for oversized reports."
    method: "Dependency-only: compared the dataset-loading paragraph change and its reference here; Temporal workflows and the rest of this note were not re-verified."
    status: unknown
  - by: "codex/benchmark-grading-evidence-review"
    at: "2026-10-12T14:45:00Z"
    details: "Dataset-loading now documents selected-report companion errors and rubric recovery after archive restoration."
    method: "Dependency-only: searched rubric, grading and dataset-loading references and compared the note diff; Temporal workflows and the rest of this note were not re-verified."
    status: unknown
  - by: "codex/benchmark-grading-evidence"
    at: "2026-10-12T13:48:00Z"
    details: "Dataset-loading note gains a dependency-only grading-display attestation; no workflow or schedule changes."
    method: "Dependency-only: searched dataset-loading references and compared its note diff; Temporal implementation and the remaining note were not re-read."
    status: unknown
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): a note this change's dependency-only entries cascade from; the Docker lane's publish hold changed in sandbox.py, the jobs and run-groups routers and the worker's remap, and this note's own text was not changed."
    method: "Dependency-only: not read against the change; named only because a note it depends on gained an entry. The note was not re-read."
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
    details: "Attestation only (target reads, 2026-10-12): run-submission.md, which this note depends on, gained a sentence on how a target read releases its session row before signing and takes a target-read slot; this note describes no upload."
    method: "Searched the note for upload_slot, UploadSlot, target_slot, target read, upload session and /targets; the only hit is signed runner publications, which are unrelated. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T17:58:09Z"
    details: "Attestation only (upload sessions, 2026-10-11): run-submission.md gained the upload-session passage (ge push lists files, sends the missing ones to storage, finalize checks and indexes); nothing this note describes changed."
    method: "Searched this note for upload, bundle and finalize; its passages describe job dispatch and the worker, which upload sessions do not touch."
    status: pass
  - by: "claude/rerun-cleanup"
    at: "2026-10-11T23:41:14Z"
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
    at: "2026-10-12T04:46:08Z"
    details: "Attestation only: dataset-loading-pipeline.md, which this note depends on, gained only an attestation (the trial detail's regrade-eligibility outage handling). No workflow or schedule changes."
    method: "Searched this body for trials.py, regrade eligibility and storage outages; it describes workflows, not the trial page."
  - by: "claude/runs-across-versions"
    at: "2026-10-12T03:55:07Z"
    details: "Attestation only: run-submission.md, which this note depends on, gained a paragraph on reading a task's graded runs across its versions (task_graded_run_count, POST /runs/by-tasks, GET /runs all_versions). Nothing this note describes changes."
    method: "Searched this body for task versions, GET /runs and graded runs: it describes workflows, not run reads."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T03:59:31Z"
    details: "Attestation only: run-submission.md, which this note depends on, gained a section on deleting a task version with its runs (POST /tasks/{id}/delete), which reuses owner-confirmed run deletion unchanged. Searched this body for deletion: its owner-run-deletion paragraph still holds; no workflow or schedule changes."
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:52:27Z"
    details: "Attestation only: run-submission.md, which this note depends on, gained one sentence on job_submissions.sandbox_graded_in_place (gcpbatch grades a task Harbor cannot regrade in place). Nothing this note describes changes."
    method: "Attestation only: searched the body for [[steps]], multi-step, shared mode, environment_mode, sandbox columns, environment_kwargs and grader phase; its body names none of them; its one sandbox hit is the image-build setup failure kind, unchanged. Not re-read otherwise."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T20:02:20Z"
    details: "Run again (2026-10-11): attestation only. Searched this note for rerun, launch and run group submission; it describes the workflows, which a rerun starts through the same submit path as a launch, so no claim here moves."
    method: "Searched the note; not otherwise re-read."
    status: pass
  - by: "claude/repo-import-owner-trust"
    at: "2026-10-11T22:00:00Z"
    details: "Attestation only (trust removal, 2026-10-11): run-submission.md, which this note depends on, now says author-scoped versions and drafts build on demand without a trust receipt; searched this body for trust, run_readiness and source builds, and nothing it describes changed."
    method: "run-submission.md, which this note depends on, now says author-scoped versions and drafts build on demand without a trust receipt; searched this body for trust, run_readiness and source builds, and nothing it describes changed."
  - by: "claude/in-app-plugins"
    at: "2026-10-12T03:00:00Z"
    details: "In-app plugins (2026-10-11): the control-queue paragraph names PluginRunWorkflow and the patched dispatcher pass that starts it; replaces this branch's earlier attestation that plugin_run jobs used JobWorkflow."
    method: "Read the paragraph against ge_worker.plugin_runs (plugin_run_workflow_id, dispatch_start_plugin_runs), workflows/plugin_run.py, the dispatcher's patched pass and main.py's control worker registration."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-10T22:10:00Z"
    details: "Attestation only (server credential check, 2026-10-10): run-submission.md, which this note depends on, gained sentences on the API's credential check for bundle and skill-overlay uploads; nothing this note describes changed."
    method: "Server credential check (2026-10-10): searched the body for upload, /bundles, skill-overlays, credential check and --allow; it names none of them. Not re-read otherwise."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-10T22:17:22Z"
    details: "Attestation only (run readiness): no note text changes; run-submission.md gained one paragraph on run_readiness on task reads."
    method: "Searched this note for readiness, trust, admission and task reads; its readiness and admission passages are about runner images and worker capacity, which this diff does not touch. Not re-read otherwise."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T11:57:12Z"
    details: "Attestation only (result key, 2026-10-11): run-submission.md's launch-hold section gained the launcher's resultKey, a web-only change."
    method: "Searched this note's body for launcher, resultKey, onLaunchingChange and selection; nothing here describes the web launcher, so nothing it says changed. The rest of the note was not re-read."
  - by: "claude/benchmark-all-runs"
    at: "2026-10-11T12:00:00Z"
    details: "Attestation only (custom benchmark runs filter, 2026-10-11): run-submission.md gained a section on the custom_benchmark filter of GET /runs and /runs/active; no workflow, queue or job-state claim here moves."
    method: "Searched this note for runs.py, list_runs, GET /runs and run listing; it describes only the job_submissions state machine and workflows, which the filter does not touch."
    status: pass
  - by: "claude/timeout-scores-zero"
    at: "2026-10-11T02:30:00Z"
    details: "Timeout scores zero (2026-10-10): the agent-time-limit paragraph now says a rewardless timeout scores 0 and the worker promotes its Harbor-failed job to succeeded once every trial is graded."
    method: "Timeout scores zero (2026-10-10): read that paragraph against _promote_graded_timeouts and its call before usage reconciliation and _demote_failed_attempts in ge_worker/service.py, and the worker tests; the rest of the note was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    details: "Attestation only (ge-analyze, 2026-10-10): run-submission.md gained an attestation for the analyses rename; no note text here changes."
    method: "ge-analyze (2026-10-10): searched this note for analysis and Alembic claims; it names no analysis route or table."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:45:35Z"
    method: "Attestation only: run-submission.md gained a verification stamp for the orgs migration; no run-submission claim this note relies on changed, and task orgs add no workflow, queue or worker activity."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T01:30:00Z"
    details: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): run-submission.md, which this note depends on, now says an unchanged-judge regrade keeps only its judge's route and that bounded_tree_digest admits in-tree symlinks; nothing this note describes changed."
    method: "Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route and artifacts_digest; the regrade rehash sentences still hold. Not re-read otherwise."
    status: pass
  - by: "claude/repo-evals-import"
    at: "2026-10-10T17:40:00Z"
    details: "Repo imports (2026-10-10): the control queue's worker now also serves RepoImportWorkflow, started by POST /repo-sources/{id}/imports; the paragraph on the kinds of work names it. Earlier: Attestation only (repo sources, 2026-10-10): dataset-loading-pipeline.md and run-submission.md, which this note depends on, gained only an attestation stamp; nothing this note describes changed."
    method: "Repo imports (2026-10-10): read 'One server, three kinds of work' against worker main.py and temporal_control.start_repo_import and added the lines; the rest was not re-read. Earlier: Repo sources (2026-10-10): the dependency change is a frontmatter stamp with no body edit. Not re-read otherwise."
    status: pass
  - by: "claude/cli-judge-effort"
    at: "2026-10-10T15:44:11Z"
    method: "Local gate judge effort: searched this note for effort, ge push, task validate and local gate; it describes none of them, and this branch changes only the CLI's local gate and one ge-core lookup. Nothing here changed."
    status: pass
  - by: "claude/github-app-repo-sources"
    at: "2026-10-10T12:20:00Z"
    details: "Attestation only (repo sources, 2026-10-10): dataset-loading-pipeline.md and run-submission.md, which this note depends on, gained only an attestation stamp; nothing this note describes changed."
    method: "Repo sources (2026-10-10): the dependency change is a frontmatter stamp with no body edit. Not re-read otherwise."
    status: pass
  - by: "codex/skill2env-docs-consolidation"
    at: "2026-10-10T13:50:46.220869+00:00"
    method: "Conflict repair: preserved main body and verification records at eda2f56c2; changed only incoming Skill2Env links to the consolidated specification. Checked the unchanged main body after link normalization. Other passages were not re-verified."
    status: pass
  - by: "claude/self-service-api-keys"
    at: "2026-10-09T19:45:00Z"
    details: "Attestation only (per-user upload slots, 2026-10-09): no note text changes; run-submission.md gained one sentence on the skill-overlay upload holding an upload slot. Earlier: Attestation only (owner trust, 2026-10-08): no note text changes; run-submission.md gained one sentence on the author trust receipt in its Immutable source dependencies section. Earlier: Merge of main (#784) into round analyses (2026-10-08): both sides' stamps kept; the merge changed no note text except the schema-head sentence where named. Main: Rounds keyed by the model (2026-10-08): Attestation only: no note text changes; run-submission's leaderboard paragraph now says a round is keyed by its model and may be completed under another judge. Earlier: Attestation only (round analyses, 2026-10-08): run-submission.md was restamped for this branch; the branch adds no worker sweep, schedule or job kind, so nothing this note describes changed. Earlier: Completed round ids (2026-10-08): the housekeeping list adds round-registry, every 5 minutes, running register_completed_rounds. Earlier: Merge with main (2026-10-07): no text change beyond main's own; both histories kept. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: Gateway pick past the page (2026-10-07): Attestation only: no note text changes; run-submission.md gained one paragraph in its launch-gate section about a gateway pick past the roster's embedded page. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph, and dataset-loading-pipeline.md changed only its verified entry. Earlier: Attestation only (Regrade button, 2026-10-07): no note text changes; run-submission.md gained a bullet on the operator's Regrade action. Earlier: Attestation only (run-group retry panel, 2026-10-07): no note text changes; run-submission.md's operator retry bullets changed (an operator's retry reruns the agent and has no spend ceiling). Earlier: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; run-submission.md gained one paragraph on the reasoning literal a self-hosted route freezes, which no link from this note points at. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; run-submission.md gained a paragraph on self-hosted routes. Earlier: Attestation only (viewer time zone, 2026-10-06): no note text changes; run-submission.md changed one sentence on how the stock-out note prints its clock. Earlier: Attestation only (round completion spend limit, 2026-10-06): round completion carries a spend limit; no claim in this note moves. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): no note text changes. Earlier: Attestation only (launch spend limit, 2026-10-06): the worker still mints each key with the budget its route row holds; no claim in this note moves. Earlier: Owner deletion (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion, run_outputs and trial_artifacts; seven new retention checks pass. No workflow, provider or cloud execution is attested. Earlier: Image platform (2026-10-05): one sentence saying a staging failure is a non-retryable job failure and no workflow contract changed. Earlier: Own-key routes, review fixes (2026-10-05): the gateway-route sweep clause also names entries of replaced keys and the function's new name. Earlier: Own-key routes (2026-10-05): the Schedules list says the gateway-route sweep also deletes the gateway entries of revoked own-key logins. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; tls.sh's working folder moved to ~/.cache/ge-ops and this note describes no local path of that script. Earlier: Host queue only where served (2026-10-05): the queue paragraph says who resolves the host queue, and the control paragraph says the flock no longer covers control. Earlier: EC2 lane retired (2026-10-05): the admit paragraph drops the default-lane-that-holds-a-VM clause and the host queue row lists docker and gke. Earlier: PR 681: only the new conversion storage clarification; wheels use shared CAS, plugin records are retained outside Harbor purge. Storage map pointer (2026-10-05): 'Run groups and retries' now names run-submission's 'Where run files live' section; no orchestration behaviour changed. Earlier: Worker probe lifetime (2026-10-03): queued calls return while their shared probe runs; shutdown gathers probes before transport closure. Scope is the queued-probe paragraph. Earlier: Runner receipt signal (2026-10-03): mismatched publication identities are ignored without replacing retained receipts or failing workflow tasks. Earlier: Temporal DNS (2026-10-03): the Server section says Tailscale joins with --accept-dns=false and why (live-migration outage: MagicDNS as sole resolver cut the Cloud SQL proxy off). From main: Merge with main (2026-10-07): retained both branches' scoped verification histories; the note body merged without conflicts. Earlier: Gateway pick past the page (2026-10-07): Attestation only: no note text changes; run-submission.md gained one paragraph in its launch-gate section about a gateway pick past the roster's embedded page. Earlier: Merge with main (2026-10-07): retained both branches' scoped verification histories; the note body merged without conflicts. Earlier: Graded agent timeouts (2026-10-07): the run-group paragraph records that completed grading retains the earned score and lets the worker keep a successful terminal result; workflow and activity contracts are unchanged. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; run-submission.md gained a section on owner names in the run groups table and a clause in its leaderboard paragraph, and dataset-loading-pipeline.md changed only its verified entry. Earlier: Attestation only (Regrade button, 2026-10-07): no note text changes; run-submission.md gained a bullet on the operator's Regrade action. Earlier: Attestation only (run-group retry panel, 2026-10-07): no note text changes; run-submission.md's operator retry bullets changed (an operator's retry reruns the agent and has no spend ceiling). Earlier: Compute credential (2026-10-07): attestation only. This branch changed only the verified block in the frontmatter of okf/architectures/run-submission.md (an attestation for an openapi.json enum value); its body is unchanged, so nothing this note takes from it moved. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; run-submission.md gained one paragraph on the reasoning literal a self-hosted route freezes, which no link from this note points at. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; run-submission.md gained a paragraph on self-hosted routes. Earlier: Attestation only (viewer time zone, 2026-10-06): no note text changes; run-submission.md changed one sentence on how the stock-out note prints its clock. Earlier: Attestation only (round completion spend limit, 2026-10-06): round completion carries a spend limit; no claim in this note moves. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): no note text changes. Earlier: Attestation only (launch spend limit, 2026-10-06): the worker still mints each key with the budget its route row holds; no claim in this note moves. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): no note text changes. Earlier: Owner deletion (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion, run_outputs and trial_artifacts; seven new retention checks pass. No workflow, provider or cloud execution is attested. Earlier: Image platform (2026-10-05): one sentence saying a staging failure is a non-retryable job failure and no workflow contract changed. Earlier: Own-key routes, review fixes (2026-10-05): the gateway-route sweep clause also names entries of replaced keys and the function's new name. Earlier: Own-key routes (2026-10-05): the Schedules list says the gateway-route sweep also deletes the gateway entries of revoked own-key logins. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; tls.sh's working folder moved to ~/.cache/ge-ops and this note describes no local path of that script. Earlier: Host queue only where served (2026-10-05): the queue paragraph says who resolves the host queue, and the control paragraph says the flock no longer covers control. Earlier: EC2 lane retired (2026-10-05): the admit paragraph drops the default-lane-that-holds-a-VM clause and the host queue row lists docker and gke. Earlier: PR 681: only the new conversion storage clarification; wheels use shared CAS, plugin records are retained outside Harbor purge. Storage map pointer (2026-10-05): 'Run groups and retries' now names run-submission's 'Where run files live' section; no orchestration behaviour changed. Earlier: Worker probe lifetime (2026-10-03): queued calls return while their shared probe runs; shutdown gathers probes before transport closure. Scope is the queued-probe paragraph. Earlier: Runner receipt signal (2026-10-03): mismatched publication identities are ignored without replacing retained receipts or failing workflow tasks. Earlier: Temporal DNS (2026-10-03): the Server section says Tailscale joins with --accept-dns=false and why (live-migration outage: MagicDNS as sole resolver cut the Cloud SQL proxy off)."
    method: "Per-user upload slots (2026-10-09): searched this note for overlay, upload, store_streamed and 429; it names none, so the new upload-slot sentence in run-submission.md moves no claim here. The body was not otherwise re-read. Earlier: Owner trust (2026-10-08): searched this note for source, receipt, trusted and admission; nothing it states rests on the source-approval paragraph. Earlier: Merge of main (#784) into round analyses (2026-10-08): checked the merged note holds both sides' sentences unchanged. Main: Rounds keyed by the model (2026-10-08): Attestation only: read the round-registry sentence (register_completed_rounds every five minutes); the sweep is unchanged and now reads model-only digests. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for round analyses and for the schedule list; the branch changes neither. Not re-read otherwise. Earlier: Completed round ids (2026-10-08): read the added clause against schedules.py (the new Sweep row) and JobService.register_completed_rounds; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): only the stamps conflicted, with main's graded-timeout and trial-page changes; both branches' verification histories are kept in this stamp and the note bodies merged without conflict. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Gateway pick past the page (2026-10-07): Attestation only: searched this note for launch-gate, embedded page, agentOffersGatewayModel, harness-routing, run-setup, truncated, targetIsCurrent, runTargetRefusal and gateway_models; it names none, and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none, and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Attestation only (Regrade button, 2026-10-07): read the Run groups and retries paragraph and the three links to run-submission.md; none describes operator retry actions. The body was not otherwise re-read. Earlier: Attestation only (run-group retry panel, 2026-10-07): read the Run groups and retries paragraph and the three links to run-submission.md; the spend ceiling it names bounds the automatic retry of a source builder failure, which this change keeps. The body was not otherwise re-read. Earlier: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): read the three links to run-submission.md (runner image readiness, where run files live, owner deletion); none is the changed paragraph. The body was not otherwise re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; searched the body for self-hosted, alias, gateway route and funding; the one hit is Temporal's own hosting. The body was not otherwise re-read. Earlier: Attestation only (viewer time zone, 2026-10-06): searched the body for last seen, stock-out, UTC and time zone; no hit. The body was not otherwise re-read. Earlier: Attestation only (round completion spend limit, 2026-10-06): required because run-submission.md changed two sentences on round completion; searched this body for round completion, complete this round, max_spend and spend limit: no hits, so no claim moves. Earlier: Skill2Env integration (2026-10-06): read only the Skill2Env passage against JobService cancellation, admission and API plugin callbacks; 379 scoped worker, API lifecycle and migration checks passed after nine new controls failed before the fix. The runbook requires the current Alembic head and retains the hosted-admission limitation. No live cloud acceptance or whole-note verification is attested. Earlier: Attestation only (launch spend limit, 2026-10-06): run-submission.md gains a section on a launch's own per-task gateway spend limit; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461: the hits are the preparation hold budget, the placement budget and continue-until-budget, none about a run's gateway budget. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): ALEMBIC_HEAD moved to a merge revision with no schema operations; searched the body for alembic, schema, migration and head and found no claim that names a revision id. Earlier: Owner deletion (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion, run_outputs and trial_artifacts; seven new retention checks pass. No workflow, provider or cloud execution is attested. Earlier: Image platform (2026-10-05): read the added sentence against the LocalImageUnavailable handler in ge_worker/service.py; attests that sentence only, no workflow or activity was read. Earlier: Own-key routes, review fixes (2026-10-05): read the clause against JobService.sweep_gateway_routes and sweep_stale_login_models. Earlier: Own-key routes (2026-10-05): read that clause against JobService.sweep_gateway_routes, which calls sweep_stale_login_models after _sweep_terminal_gateway_routes in the same session; test_a_revoked_logins_entries_leave_the_gateway_on_the_sweep covers the sweep and its retry. Earlier: No OS temp folder in tooling (2026-10-05): searched the body for tls.sh and tmp: neither appears. Earlier: Host queue only where served (2026-10-05): read against ge_worker/main.py (host_queue_for, locked_queues), lanes.task_queue_for and control_lease.py; test_only_the_host_queue_is_locked and test_a_host_lane_job_cannot_be_routed_without_a_host_queue pass. Earlier: EC2 lane retired (2026-10-05): read against ge_worker/service.py admission (the host and VM caps as they were before PR 618, its two ec2 tests removed) and lanes.WORKER_LOCAL_ENVIRONMENTS (test_local_lanes_run_on_their_host_and_hold_no_vm). Earlier: Read only that clarification against Skill2Env _launch/object_name/runtime and run_purge eligible_jobs_query. No cloud acceptance, deletion or whole-note verification is attested. Read the Run groups and retries section; it states no storage location, so only the cross-reference was added. Earlier: Shared production publisher routing (2026-10-05): replaced two removed historical source links with the current dataset-loading and run-submission notes; read only the added connection and cutover paragraph against runner_workflow_client, configure_runner_publications, JobService._runner_images_client and the exact-run query in _prepare_runner_image; routing tests exercise build, result and retained receipt calls while dataset requests remain local. Source snapshot ownership: actual Git 2.39 shared-clone regression fails on the prior provisioner and passes after exact admin-directory registration on the existing VM. No current trial or whole-note verification is attested. Earlier: Existing-permission retry (2026-10-04): read the repair passages against the attended installer. The real-Git retry regression fails on e5f38e327; 16 installer checks pass locally with three Linux skips, and all 19 pass on the existing Linux VM after that regression fails on prior source. Outside private-file canary mode and bytes stay unchanged. No new live activation, build, trial or whole-note verification is attested. Earlier: Restrictive umask review (2026-10-04): read only the corrected activation-retention and deployment-permission passages against provision.sh and the unchanged real-Git repeat regression. Two new shell/Git permission regressions failed on published source and pass with explicit known_hosts mode/group plus non-secret checkout umask. 15 installer checks pass locally with three Linux skips; all 18 pass on the existing Linux VM after the two prior-source regressions fail there. This entry does not attest a new live activation, build, trial or whole-note verification. Earlier: Repeat install retention (2026-10-04): read the same-revision retention passage against the provisioner removal guard. The real-Git repeat-install regression fails on prior source; 13 installer checks pass locally with three Linux-only skips, and all 16 pass on Linux after its prior-source regression fails. Reinstalling the active revision preserves rollback checkouts; genuine upgrades still prune and uv cache cleanup still runs. This tests installer behavior only, not a new live activation, build, trial or whole-note verification. Earlier: Identity boundary (2026-10-04): read the changed account-separation passages against RunnerCloudBuildSettings. The equality regression fails on prior source; all 26 focused Cloud Build checks pass after the fix, including distinct and unset-controller compatibility. Explicit controller/build equality refuses settings validation. This is source validation only, not a new live rollout, build, trial or whole-note verification. Earlier: Managed release retention (2026-10-04): read the changed installer retention passages against provision.sh. The real-Git retention regression fails on prior source; 12 installer checks pass locally, with three Linux-only checks skipped. On Linux, three new regressions fail on prior source and all 15 installer checks pass after the fix. Current and preceding registered managed revisions survive; protected paths remain untouched, cleanup failures warn, and readiness failure skips cleanup. This tests installer behavior only, not a signer restart, build, trial or whole-note verification. Earlier: Cache warning (2026-10-04): a fresh real-shell regression failed when cleanup returned 1 after healthy activation; nine installer checks pass locally, two Linux activation checks skipped; all eleven pass on Linux after the regression failed there. Failed cache pruning reports a warning while preserving activation success; failed readiness still fails and skips pruning. This tests the installer only; the running signer code is unchanged. Earlier: Existing-host feedback (2026-10-04): read only changed signer installation, trust-version and Temporal metadata-isolation passages against the attended provisioner, fetch_trust, units and nft policy. 244 focused checks passed locally; three Linux-only checks were skipped there. On Linux, seven metadata-isolation regressions failed on prior source and all eight checks passed after the fix, including real IPv4/IPv6 HTTP and DNS-over-TCP probes in a fresh network namespace. All nine attended installer checks passed on Linux; three prior-source installer regressions and separate interpreter/prune regressions failed before fixes. Automatic application updating was removed; image builds still fetch reviewed main on demand. Root, proxy and signer remain trusted metadata principals. This entry does not attest final runtime rollout, a new build/trial, reboot or whole-note verification. Earlier: Rejection-write failure (2026-10-04): the Linux /dev/full regression failed on b1e3c2fdb and passes after restoring the old link before a guarded marker write; all nine release/provision checks pass. Existing-host update b1e3c2fdb activated as 37512@ge-dev-temporal; Type=notify waited 41 seconds for Temporal startup, service restarts remain zero, and matching signer trust, metadata credential renewal, Cloud Build list access, private registry inspection and both fresh poller types passed again. No build, trial or whole-note verification is attested. Earlier: Review fixes (2026-10-04): read only signer update, readiness and trust-rotation passages against the current scripts, Type=notify unit and runner_main. 218 focused tests passed locally; four Linux release tests were skipped there. On existing Linux, three new regressions failed on prior scripts and all eight release/provision checks passed with fixed scripts. Actual rename-then-interruption trust regression failed before its fix; six trust checks pass. Unix readiness datagram and worker-context ordering checks pass. Reviewed-main installer authority is documented as a remaining TM-17/TM-24 risk, not sandboxing or formal risk acceptance. These checks launch no build or trial and do not attest new runtime activation or whole-note verification. Earlier: Production signer activation (2026-10-04): existing ge-dev-temporal serves both ge-runner-images poller types as 35777@ge-dev-temporal. Matching Secret Manager signer trust, VM metadata controller credential renewal, private registry inspection, Cloud Build list access and enabled signer/release timer passed live. Main API readiness and worker state/restart count passed. Three real-Git Linux release checks passed after failing on prior scripts; systemd rejected the old SSH assignment and accepted the corrected unit. Mac signer remains disabled. No new trial, reboot or whole-note verification is attested. Earlier: Existing-host signer (2026-10-04): read only the added placement and Mac-independence passages against runner_main, controller_credentials, fetch_trust and the systemd/provision/release assets. Optional controller impersonation regression failed on prior code; 210 focused controller, executor, admission, registry, trust-fetch and role checks passed; key rotation now removes replaced private files. This entry does not attest production startup, the release timer or the whole note. Earlier: Optional daily build limits (2026-10-04): read only the added builder-limit passage against RunnerCloudBuildSettings and claim_build_budget. Three regression cases failed before the change; 188 focused admission, executor, activity and Cloud Build checks passed afterward. Default configuration permits a fourth distinct successful build; explicit count-only, runtime-only and combined limits still refuse exhaustion. No new cloud build, trial or whole-note verification is attested. Earlier: Current combined checkout: 1,042 adapter, worker, SQL-policy, migration and Temporal checks passed in 86.85 seconds on the owned ge_test_runner636_final database; 43 focused restart, fault and policy checks also passed. This attests only the runner-preparation changes; current-head cloud acceptance is checked separately. Earlier: Read the queued-probe paragraph against JobService._runner_image_reasons and close. Parent-checkout worker regressions pass 78 tests, including 1,000 queued callers, shutdown and the real Git checkout cases omitted by the isolated cache run. No deployment or whole-note verification is attested. Earlier: Read the runner publication paragraph against RunnerPublicationWorkflow.record and TemporalDatasetWorkflowClient.record_runner_publication; the real Temporal regression covers retained queries and a later valid update. Scope is this paragraph. Earlier runner preparation review: Read lane admission after the EC2 main merge: image-proof readiness and identity invalidation use bootstrap image lanes; local VM holds still bound cap_local and decrement cap_vms. Runner preparation and cross-host slot checkpoints remain before provider create. Source inspection and focused preparation regressions, no live EC2 changes. Earlier: Read against infra/temporal/provision.sh (tailscale up/set --accept-dns=false) and the 2026-10-03 incident on ge-dev-temporal (migrateOnHostMaintenance 07:51 UTC, tailscaled watchdog, proxy DNS failures); test_tailscale_never_takes_over_the_vms_dns red then green. Earlier: CLI model listing (2026-10-02): the housekeeping list names cli-model-listing; read against ge_worker/cli_model_listing.py (run_listing_sweep, _list_one, _write), schedules.py, service.py list_cli_models, settings.py cli_model_listing_concurrency and config.py cli_model_listing_enabled; test_cli_model_listing and test_schedules green. Earlier: PR 766 feedback: read changed Studio sections against nonblocking reservation, live verification, model identity and worker admission regressions; then as before: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. From main: Compared the three frontmatter versions and preserved each branch's additions. The note body was not re-verified. Earlier: Gateway pick past the page (2026-10-07): Attestation only: searched this note for launch-gate, embedded page, agentOffersGatewayModel, harness-routing, run-setup, truncated, targetIsCurrent, runTargetRefusal and gateway_models; it names none, and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Compared the three frontmatter versions and preserved each branch's additions. The note body was not re-verified. Earlier: Read only the run-group paragraph against results.ingest_trial_result and JobService._demote_failed_attempts; the worker timeout regression fails before the ingest fix and passes afterward for zero and partial rewards. The rest of the note was not re-verified. Earlier: User profiles (2026-10-07): Attestation only: searched this note for owner column, display_name, leaderboard, submitted_by and identity/names; it names none, and its links into run-submission.md point at sections this change did not edit. The body was not otherwise re-read. Earlier: Attestation only (Regrade button, 2026-10-07): read the Run groups and retries paragraph and the three links to run-submission.md; none describes operator retry actions. The body was not otherwise re-read. Earlier: Attestation only (run-group retry panel, 2026-10-07): read the Run groups and retries paragraph and the three links to run-submission.md; the spend ceiling it names bounds the automatic retry of a source builder failure, which this change keeps. The body was not otherwise re-read. Earlier: Compute credential (2026-10-07): read the branch's diff of okf/architectures/run-submission.md and confirmed every changed line is inside its frontmatter. This note's body was not re-read. Earlier: Compaction switch (2026-10-07): read the three sentences that link to run-submission.md and the _render_config sentence; they point at sections this change did not touch (the change adds one 'Compaction switch' section there); the rest of the body was not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): read the three links to run-submission.md (runner image readiness, where run files live, owner deletion); none is the changed paragraph. The body was not otherwise re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; searched the body for self-hosted, alias, gateway route and funding; the one hit is Temporal's own hosting. The body was not otherwise re-read. Earlier: Attestation only (viewer time zone, 2026-10-06): searched the body for last seen, stock-out, UTC and time zone; no hit. The body was not otherwise re-read. Earlier: Attestation only (round completion spend limit, 2026-10-06): required because run-submission.md changed two sentences on round completion; searched this body for round completion, complete this round, max_spend and spend limit: no hits, so no claim moves. Earlier: Skill2Env integration (2026-10-06): read only the Skill2Env passage against JobService cancellation, admission and API plugin callbacks; 379 scoped worker, API lifecycle and migration checks passed after nine new controls failed before the fix. The runbook requires the current Alembic head and retains the hosted-admission limitation. No live cloud acceptance or whole-note verification is attested. Earlier: Attestation only (launch spend limit, 2026-10-06): run-submission.md gains a section on a launch's own per-task gateway spend limit; searched this body for budget, max_spend, spend limit, spend cap, per-run and 461: the hits are the preparation hold budget, the placement budget and continue-until-budget, none about a run's gateway budget. Earlier: Attestation only (Alembic merge revision b980fe205c1b, 2026-10-06): ALEMBIC_HEAD moved to a merge revision with no schema operations; searched the body for alembic, schema, migration and head and found no claim that names a revision id. Earlier: Owner deletion (2026-10-06): read only the new owner-deletion paragraph against owned_run_deletion, run_outputs and trial_artifacts; seven new retention checks pass. No workflow, provider or cloud execution is attested. Earlier: Image platform (2026-10-05): read the added sentence against the LocalImageUnavailable handler in ge_worker/service.py; attests that sentence only, no workflow or activity was read. Earlier: Own-key routes, review fixes (2026-10-05): read the clause against JobService.sweep_gateway_routes and sweep_stale_login_models. Earlier: Own-key routes (2026-10-05): read that clause against JobService.sweep_gateway_routes, which calls sweep_stale_login_models after _sweep_terminal_gateway_routes in the same session; test_a_revoked_logins_entries_leave_the_gateway_on_the_sweep covers the sweep and its retry. Earlier: No OS temp folder in tooling (2026-10-05): searched the body for tls.sh and tmp: neither appears. Earlier: Host queue only where served (2026-10-05): read against ge_worker/main.py (host_queue_for, locked_queues), lanes.task_queue_for and control_lease.py; test_only_the_host_queue_is_locked and test_a_host_lane_job_cannot_be_routed_without_a_host_queue pass. Earlier: EC2 lane retired (2026-10-05): read against ge_worker/service.py admission (the host and VM caps as they were before PR 618, its two ec2 tests removed) and lanes.WORKER_LOCAL_ENVIRONMENTS (test_local_lanes_run_on_their_host_and_hold_no_vm). Earlier: Read only that clarification against Skill2Env _launch/object_name/runtime and run_purge eligible_jobs_query. No cloud acceptance, deletion or whole-note verification is attested. Read the Run groups and retries section; it states no storage location, so only the cross-reference was added. Earlier: Shared production publisher routing (2026-10-05): replaced two removed historical source links with the current dataset-loading and run-submission notes; read only the added connection and cutover paragraph against runner_workflow_client, configure_runner_publications, JobService._runner_images_client and the exact-run query in _prepare_runner_image; routing tests exercise build, result and retained receipt calls while dataset requests remain local. Source snapshot ownership: actual Git 2.39 shared-clone regression fails on the prior provisioner and passes after exact admin-directory registration on the existing VM. No current trial or whole-note verification is attested. Earlier: Existing-permission retry (2026-10-04): read the repair passages against the attended installer. The real-Git retry regression fails on e5f38e327; 16 installer checks pass locally with three Linux skips, and all 19 pass on the existing Linux VM after that regression fails on prior source. Outside private-file canary mode and bytes stay unchanged. No new live activation, build, trial or whole-note verification is attested. Earlier: Restrictive umask review (2026-10-04): read only the corrected activation-retention and deployment-permission passages against provision.sh and the unchanged real-Git repeat regression. Two new shell/Git permission regressions failed on published source and pass with explicit known_hosts mode/group plus non-secret checkout umask. 15 installer checks pass locally with three Linux skips; all 18 pass on the existing Linux VM after the two prior-source regressions fail there. This entry does not attest a new live activation, build, trial or whole-note verification. Earlier: Repeat install retention (2026-10-04): read the same-revision retention passage against the provisioner removal guard. The real-Git repeat-install regression fails on prior source; 13 installer checks pass locally with three Linux-only skips, and all 16 pass on Linux after its prior-source regression fails. Reinstalling the active revision preserves rollback checkouts; genuine upgrades still prune and uv cache cleanup still runs. This tests installer behavior only, not a new live activation, build, trial or whole-note verification. Earlier: Identity boundary (2026-10-04): read the changed account-separation passages against RunnerCloudBuildSettings. The equality regression fails on prior source; all 26 focused Cloud Build checks pass after the fix, including distinct and unset-controller compatibility. Explicit controller/build equality refuses settings validation. This is source validation only, not a new live rollout, build, trial or whole-note verification. Earlier: Managed release retention (2026-10-04): read the changed installer retention passages against provision.sh. The real-Git retention regression fails on prior source; 12 installer checks pass locally, with three Linux-only checks skipped. On Linux, three new regressions fail on prior source and all 15 installer checks pass after the fix. Current and preceding registered managed revisions survive; protected paths remain untouched, cleanup failures warn, and readiness failure skips cleanup. This tests installer behavior only, not a signer restart, build, trial or whole-note verification. Earlier: Cache warning (2026-10-04): a fresh real-shell regression failed when cleanup returned 1 after healthy activation; nine installer checks pass locally, two Linux activation checks skipped; all eleven pass on Linux after the regression failed there. Failed cache pruning reports a warning while preserving activation success; failed readiness still fails and skips pruning. This tests the installer only; the running signer code is unchanged. Earlier: Existing-host feedback (2026-10-04): read only changed signer installation, trust-version and Temporal metadata-isolation passages against the attended provisioner, fetch_trust, units and nft policy. 244 focused checks passed locally; three Linux-only checks were skipped there. On Linux, seven metadata-isolation regressions failed on prior source and all eight checks passed after the fix, including real IPv4/IPv6 HTTP and DNS-over-TCP probes in a fresh network namespace. All nine attended installer checks passed on Linux; three prior-source installer regressions and separate interpreter/prune regressions failed before fixes. Automatic application updating was removed; image builds still fetch reviewed main on demand. Root, proxy and signer remain trusted metadata principals. This entry does not attest final runtime rollout, a new build/trial, reboot or whole-note verification. Earlier: Rejection-write failure (2026-10-04): the Linux /dev/full regression failed on b1e3c2fdb and passes after restoring the old link before a guarded marker write; all nine release/provision checks pass. Existing-host update b1e3c2fdb activated as 37512@ge-dev-temporal; Type=notify waited 41 seconds for Temporal startup, service restarts remain zero, and matching signer trust, metadata credential renewal, Cloud Build list access, private registry inspection and both fresh poller types passed again. No build, trial or whole-note verification is attested. Earlier: Review fixes (2026-10-04): read only signer update, readiness and trust-rotation passages against the current scripts, Type=notify unit and runner_main. 218 focused tests passed locally; four Linux release tests were skipped there. On existing Linux, three new regressions failed on prior scripts and all eight release/provision checks passed with fixed scripts. Actual rename-then-interruption trust regression failed before its fix; six trust checks pass. Unix readiness datagram and worker-context ordering checks pass. Reviewed-main installer authority is documented as a remaining TM-17/TM-24 risk, not sandboxing or formal risk acceptance. These checks launch no build or trial and do not attest new runtime activation or whole-note verification. Earlier: Production signer activation (2026-10-04): existing ge-dev-temporal serves both ge-runner-images poller types as 35777@ge-dev-temporal. Matching Secret Manager signer trust, VM metadata controller credential renewal, private registry inspection, Cloud Build list access and enabled signer/release timer passed live. Main API readiness and worker state/restart count passed. Three real-Git Linux release checks passed after failing on prior scripts; systemd rejected the old SSH assignment and accepted the corrected unit. Mac signer remains disabled. No new trial, reboot or whole-note verification is attested. Earlier: Existing-host signer (2026-10-04): read only the added placement and Mac-independence passages against runner_main, controller_credentials, fetch_trust and the systemd/provision/release assets. Optional controller impersonation regression failed on prior code; 210 focused controller, executor, admission, registry, trust-fetch and role checks passed; key rotation now removes replaced private files. This entry does not attest production startup, the release timer or the whole note. Earlier: Optional daily build limits (2026-10-04): read only the added builder-limit passage against RunnerCloudBuildSettings and claim_build_budget. Three regression cases failed before the change; 188 focused admission, executor, activity and Cloud Build checks passed afterward. Default configuration permits a fourth distinct successful build; explicit count-only, runtime-only and combined limits still refuse exhaustion. No new cloud build, trial or whole-note verification is attested. Earlier: Current combined checkout: 1,042 adapter, worker, SQL-policy, migration and Temporal checks passed in 86.85 seconds on the owned ge_test_runner636_final database; 43 focused restart, fault and policy checks also passed. This attests only the runner-preparation changes; current-head cloud acceptance is checked separately. Earlier: Read the queued-probe paragraph against JobService._runner_image_reasons and close. Parent-checkout worker regressions pass 78 tests, including 1,000 queued callers, shutdown and the real Git checkout cases omitted by the isolated cache run. No deployment or whole-note verification is attested. Earlier: Read the runner publication paragraph against RunnerPublicationWorkflow.record and TemporalDatasetWorkflowClient.record_runner_publication; the real Temporal regression covers retained queries and a later valid update. Scope is this paragraph. Earlier runner preparation review: Read lane admission after the EC2 main merge: image-proof readiness and identity invalidation use bootstrap image lanes; local VM holds still bound cap_local and decrement cap_vms. Runner preparation and cross-host slot checkpoints remain before provider create. Source inspection and focused preparation regressions, no live EC2 changes. Earlier: Read against infra/temporal/provision.sh (tailscale up/set --accept-dns=false) and the 2026-10-03 incident on ge-dev-temporal (migrateOnHostMaintenance 07:51 UTC, tailscaled watchdog, proxy DNS failures); test_tailscale_never_takes_over_the_vms_dns red then green. Earlier: CLI model listing (2026-10-02): the housekeeping list names cli-model-listing; read against ge_worker/cli_model_listing.py (run_listing_sweep, _list_one, _write), schedules.py, service.py list_cli_models, settings.py cli_model_listing_concurrency and config.py cli_model_listing_enabled; test_cli_model_listing and test_schedules green."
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
  - "services/worker/src/ge_worker/image_build.py"
  - "services/worker/src/ge_worker/local_supervisors.py"
  - "services/worker/src/ge_worker/main.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/worker/src/ge_worker/activity_heartbeat.py"
  - "services/api/src/ge_api/activity_heartbeat.py"
  - "services/worker/src/ge_worker/phases.py"
  - "services/worker/src/ge_worker/schedules.py"
  - "services/api/src/ge_api/db/tables/runner_preparation.py"
  - "infra/temporal/**"
---

# Temporal and Worker Orchestration

## One server, three kinds of work (source checked 2026-09-25)

Every evaluation job (`harbor_run`, `validity_gate`, `trial_analyze`) runs as one
`JobWorkflow` with id `job-<job_id>`. Legacy `image_build` jobs also enter
`JobWorkflow`; launch fails without retry and terminal progress recovery remains. A singleton
`JobDispatcherWorkflow` per deployment (id `job-dispatcher.<deployment>`) starts those workflows, delivers
cancellation, and admits capacity. Its start pass skips any row on a lane the deployment's allowlist
(`GE_RUNNER__ALLOWED_LANES`) leaves out, so the row stays unowned. Housekeeping is a registry of rows that one `reconcile.<deployment>` workflow runs (see Reconcile loop).
The deployment's control queue also serves `RepoImportWorkflow` (id `repo-import-<import_id>`), which the API
starts per repository import to read its task folders one activity each (`okf/architectures/repo-imports.md`).
It serves `CatalogSearchIndexWorkflow` (id `catalog-search-index.<deployment>`), the one builder of the catalog search
index, which API processes start or signal when the catalog changes (`okf/architectures/catalog-search-index.md`).
Each build gets one attempt (`ONE_ATTEMPT`), and the workflow runs a failed one again after `wait_after_failure` and
a 2 min gap, as that note describes.

The same queue runs `SearchV2IndexWorkflow` under a separate ID, by default
`search-v2/catalog-search-index.<deployment>`. The `search-v2-batched-backoff-v1`
patch batches asks for 60 s before a normal pass. After a failure the workflow
waits for an ask or exponential backoff, then waits a 2 min `FAILED_BUILD_GAP`.
It carries the failure count across continue-as-new when Temporal suggests it.

The `search-v2-cloud-run-v1` patch gives `search_v2_build` one launch attempt
(`ONE_ATTEMPT`). Older calls without a launch argument drain. Temporal records
the execution name so `search_v2_wait` can retry
(`RESTART_SAFE`) with the [original deadline](../runbooks/worker-loop.md#search-v2-builds).
If the launch result is lost, the workflow waits out that deadline before
failure recovery. A duplicate execution is still possible if Cloud Run accepted
the request. The [next pass](catalog-search-index.md#publishing-and-refreshing-search-v2)
checks for pending marks or missing digests before launching again.

It also serves `PluginRunWorkflow` (id `plugin-run/<analysis_id>`, 2026-10-11): an in-app plugin analysis is no
job, so the dispatcher's pass `dispatch_start_plugin_runs` (behind `workflow.patched("plugin-run-pass")`, so
running dispatcher histories replay) starts one per queued analysis its own deployment launched
(`analyses.deployment`), so stacks sharing Cloud SQL on separate Temporals never both start it. It stages, launches the Cloud Run job, then
looks at the execution once per `wake` signal with no timer of its own (`plugin-run-timerless-v1`, now a deprecated
patch marker; the 30 s pause of older histories was deleted): the execution's `/Jobs.RunJob` audit entry on `ge-run-events`, the reconcile's
execution listing, a status change on its `analyses` row or an access-changing write's
`look_at` mark wakes it. Analysis deletion signals each deleted workflow after commit; its
next activity read sees no row and ends the execution. If that signal fails, the next
`remote-lane-reconcile` pass (every `reconcile_interval_seconds`, never under 60 s, and every
300 s when that is 0) recovers it. It then retries finish with its secret intact until
hand-back and filing succeed, before deleting the secret
(`okf/architectures/run-submission.md`). Staging
heartbeats across both database transactions and its recording of inputs, with a one-minute
heartbeat timeout and a one-hour deadline per attempt. Since 2026-10-31 (#1320) it opens no
stored run file: the job reads and scrubs those, so a large selection no longer shares a GIL
with this worker's workflows, which is what stalled dispatch. Since 2026-11-02 staging has no
attempt cap (`RESTART_SAFE`, 5 s doubling to 2 min), so the worker restart each release brings
delays a run instead of failing it on the third cut; a refusal (`PluginRunUnavailable`, a
`ValueError` or a client-error `HTTPException`) is raised non-retryable by `stage` and fails the
run on its first attempt with its own message. No schedule-to-close deadline bounds the whole
activity. Every capped policy on this worker lives in `ge_worker.workflows.retry`, and each
activity on one is named in `RESTART_EXEMPT` with why a lost attempt is safe;
`test_workflow_restart_policy.py` fails a cap written anywhere else. The dataset orchestrator on
beast (`ge-dataset-orchestrator`) also restarts each release and keeps its own caps (dataset 5,
image and runner image 3): its build failures are not typed yet, so an uncapped policy would
retry a real build failure forever.
Job, plugin and dataset activities share one `heartbeating()` helper in
`ge_api.activity_heartbeat` (`ge_worker.activity_heartbeat` re-exports it). Its pulses repeat
the details the last try saved, so a retry never erases a marker a step left; plugin
imports do not initialize the job service stack. On the dataset orchestrator the five long
stages pulse under a 10-minute heartbeat timeout, and the worker shuts down with a 30 s grace;
a stage cut off by shutdown fails as a retryable `WorkerShutdown`, never a cancel
(`okf/architectures/dataset-loading-pipeline.md`).
Already scheduled activities retain the timeouts recorded in their history. Launch
cancellation waits for activity completion while a shield keeps the cancellation
request on the workflow, even when launch does not heartbeat. A patch marker preserves
TRY_CANCEL for earlier workflow histories. A failure after execution starts carries
the handle and secret references in typed failure details; the workflow recovers them
before finish, preserving cancellation when it was requested. A
comparison target waits on source analyses during staging, before creating a credential
secret or starting Cloud Run. Pending sources are checked after a 30-second workflow
timer for at most 24 hours; expiry fails with an instruction to retry once the
source finishes. A failed or cancelled source fails the comparison with a retry explanation.
Cancelling the comparison leaves its source analyses running. The
orchestrator runs `DatasetPublishWorkflow`, `DatasetImagesWorkflow`,
`CatalogSyncWorkflow`, `McpCatalogSyncWorkflow`, `ImageLivenessWorkflow` and
`RunnerPublicationWorkflow` on the dataset task queue, shared by every deployment on the
namespace. Like the
API and the job worker, it names the Analyze rebuild, follow and score drain starters on
its deployment's queues, so a publish's commit asks for those workflows instead of
running their work inside it. A dedicated trusted runner-build worker serves `RunnerImageWorkflow` on the separate
runner-image task queue. Production installs that worker as `ge-runner-image-builder`
on the existing `ge-dev-temporal` VM, with short-lived controller impersonation
from the VM's metadata identity. Macs serve local development only; production
services, credentials and release automation must work with every Mac offline.
Dataset publish and replay use the predecessor decision stored on the run row. The `GE_API_DATASET_REUSE_PREDECESSOR` setting (default off; beast's worker env template sets it on) lets the worker skip local reads and snapshots for carried objects. The publisher checks the complete CAS inventory and verifies carried SHA-256 before committing, issuing a replay receipt or updating only license fields. Cold GCS generations and local objects are streamed outside publication locks. A live GCS generation with a verified proof needs only metadata at this gate.

A registered GCS publisher checks live generations for the same manifest
independently of predecessor selection. App-bearing manifests repeat full
tree validation and can skip verified transfers. After exhausting local
transport retries or encountering a busy lease, the activity raises
`dataset_upload_deferred`. Patched workflows end this attempt and start
`DatasetRetryWorkflow` with parent close policy ABANDON. Its timer calls
`dataset_resume_upload` under [ADR-0078](../adrs/adr-0078-dataset-recovery.md).
Older histories retain the original activity retry policy. Missing objects at final verification use the
same deferral. After a lost acknowledgement, a publish retry checks admission,
taxonomy and administrator access and returns the committed run link with
a matching receipt. Mandatory replay still runs independently.
See [ADR-0077](../adrs/adr-0077-dataset-publication-commit.md).
See [ADR-0076](../adrs/adr-0076-independent-dataset-transfers.md).

The catalog worker refuses private signing configuration.
`CatalogSyncWorkflow`, `McpCatalogSyncWorkflow` and `ImageLivenessWorkflow` run
the catalogue and submit-time registry work where beast's disk is mounted, so the API never
reads it. The earlier `RunWorkflow` stub is deleted.

`RunnerImageWorkflow` deduplicates demand-driven preparation by provider,
repository and toolchain contract. It reuses a verified publication or builds
from authorized Git bundles on a fresh managed Cloud Build worker. The trusted controller verifies the pushed digest and signs locally. A RUNNING phase that prepares at
its boundary retains its exact run ID; a queued job waits on its deployment's shared verdict instead
(see Admission and launch); a cancelled job never cancels the shared build. A late joiner may replace an execution-timed-out run within its own original 45-minute hold budget; activity and application failures remain terminal.
The activity has three attempts and a 45-minute overall ceiling. Each attempt hashes its build configuration at the full configured budget, so the time left never changes the stored build intent's digest, and a retry after a failed attempt continues that intent's next sequence. A stored intent with a different digest still fails the build; within one workflow run that means the signer's recipe or pin moved. See
[runner image readiness](run-submission.md#runner-image-readiness-2026-10-01).
Its generation-fenced build slot remains global across controllers. Daily cost
ceilings are opt-in through [builder configuration](../../infra/beast/runner-publications.md#build-admission-and-aggregate-limits); retry attempts are not a daily quota.

In local development, jobs and dataset workflows stay on the local Temporal server. When
`GE_RUNNER_PUBLICATION__TEMPORAL` is set, runner preparation requests, exact build
results and retained receipt queries use that separate production connection.
No Mac signer is needed. Without the override, production uses its existing
hosted connection. Drain outstanding runner preparations before changing the
publisher endpoint or namespace; saved exact runs remain on their original server.
See [local publisher configuration](../../infra/runner-builder/README.md#local-development-uses-the-production-publisher).

`RunnerPublicationWorkflow` retains the trusted build receipt for each provider,
repository and contract. Providers read that receipt from the workflow's Temporal
history before adopting a digest, so verifying one needs no worker polling its queue;
matching OCI labels alone cannot authorize replacement. The workflow stays
running so the receipt survives completed-history expiry. The preparation build
still has its finite deadline, and old unversioned results are not receipts.

The `job_submissions` row stays the read model and the only state machine:
`phases.phase_of(row, now)` names the next step (DONE, TERMINALIZE, CANCEL,
POLL, LAUNCH, WAIT, PREPARE, ADMIT), and `JobWorkflow` loops "read the phase, run
that step's activity". Steps are `JobService` methods wrapped by
`activities.JobActivities`; each opens its own session, re-locks its row and
commits. Nothing about a job lives only in workflow history, so a lost server or
a terminated workflow is recovered from the row.

A finished job, plugin run and conversation revoke their gateway keys in a step of their own
after finish, so a refused revoke retries that step and never repeats the copies or the filing.
`job_release_gateway` follows `job_finish`, and `plugin_run_release_gateway` and
`task_qa_release_gateway` follow their finish, each on `STEP_RETRY` in `workflows/retry.py`
(2 s doubling to 1 min, no attempt limit; the two non-job steps took Temporal's default retry
before this).
Each is behind its own `workflow.patched` id (`release-gateway-after-finish-v1`,
`plugin-run-release-gateway-after-finish-v1`, `task-qa-release-gateway-after-finish-v1`), so a
history recorded before it replays the old path. A key the gateway keeps refusing fails the
step again on each attempt and logs `gateway key for … not revoked`. A job's own key logs a warning
until the eighth refusal in a row, the first ERROR (`gateway_release_escalation_attempts`, the
default derived from `STEP_RETRY`: the ack's and finish's tries, then the step's until its wait
stops growing, about a minute). A job key on a worker with no route manager is never refused, so
its counter stays at 0 and the job step logs the same ERROR as a judge's does, naming `job <id>`
(`release_gateway` in `service.py`). A judge, hosted seat, plugin-run or conversation key has no counter column, so
its step logs the same ERROR once, on the first try from the sixth on that reaches it (Temporal's
own attempt number; a heartbeat marks it sent, so a sixth try lost before logging is made up by
the seventh; `escalate_stuck_release` in `plugin_runs.py`, which the job step calls too, naming
each judge or seat role still live). A gateway restart raises no ERROR on any of them. The gateway-route sweep and
log-context purge rows are gone; the gateway cleanup workflow (below) retries a refused release.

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
marked it waiting (`wait_reason` capacity) is admissible. The `mark_waiting`
commit that makes it admissible asks for a dispatcher pass itself
(`wake_dispatcher_on_commit`), since `wait_reason` is not a column the wake trigger
reads; without it a pass that ran before the mark would leave the row to the
reconcile's wake. The dispatcher then signals `wake` to each admitted job. A workflow launches only a reservation it
just saw admitted; `job_launch` has one attempt, and any other RUNNING row
without a handle goes through `job_recover_launch`, which adopts a handle, waits
while the runtime may be live, fails an exhausted row, or requeues it.

A pending bootstrap-image lane row needs a completed preparation marker matching the SQL-selected deployment/environment policy and a verified immutable digest before capacity, Studio or group admission. `job_state` moves legacy owned rows without that proof back to PREPARE. Host-driven Harbor lanes retain their VM ceiling without this gate. An already-compatible image records its checked digest without starting a build; a built image retains its exact publication run. A job-local adapter launches that stored digest and does not read the registry. A worker-local publication-key fault waits for a selected worker and refunds an unstarted launch’s charged attempt. Mismatched policy-aware workers preserve the selected generation’s proof, exact run and permanent error while waiting within the original 45-minute budget.

The stored preparation identity includes the full configured runner reference. Explicit reference rotation invalidates queued proof; an unchanged reference keeps its exact digest even if its mutable tag moves. Actual Temporal build identities stay unchanged for publication deduplication. Missing policy blocks preparation and admission without discarding retained proof.

Queued rows share one preparation verdict per deployment, workflow identity and runner digest (`preparation_builds`, migration `20261030_preparation_builds`, since 2026-10-30). At start the control worker records a verdict for each configured runner-image lane's current contract (`prepare_runner_images`): ready with its verified digest, or a build started. A PENDING row reads that verdict and never probes: a ready verdict gives it the digest and it goes on to admission; a building one registers it as a waiter, and it waits on `wake` with no due time. Each dispatcher pass starts the `PreparationAwaiterWorkflow` (id `await-<build id>`, `USE_EXISTING`) of every build still building. The awaiter waits for the build's result, settles the verdict and wakes every waiter in one update (`settle_preparation`). It restarts a failed attempt after a 2-minute backoff and shows that attempt's error as the waiting rows' `last_error`. A launch uses that stored digest and makes no registry call, so a missing image fails when Batch pulls it and the verdict stays. A registry a phase probe cannot read keeps the exact digest within the 45-minute budget, whose failure names the last reasons it saw. A queued look that must try again (the registry or Temporal unreachable with no verdict yet, an exact digest it cannot read, worker policy not selected) holds its row (`runner_image_held_at`). A look returns `HOLD_RETRY` (`service.py`) when only a retry can end its wait. The oldest held row of each deployment, image identity and exact pinned digest (or unpinned group) gets a database-clock 30 s retry deadline (`runner_image_retry_at`); the dispatcher delivers it, and a changed runner policy or settled build can make it due at once. Any held row can consume a matching stored ready verdict without a registry or Temporal probe; under the same selected identity a pinned row keeps its exact run and digest. An owned pending registration with a retry follows registered holds when its group selects a head. A preparation departure commits an owed handoff, and a dispatcher start or wake pass drains it before due delivery. A busy group or locked head keeps its ask for a later pass without blocking other groups. The recurring `held-preparation-retry` row and its handler are removed; a reconcile input that still lists the row fails that row's child with an `AttributeError` each time its 30 s period comes due, until a control worker's start configures the loop. The loop's other rows keep running. When a head's look ends its hold, one UPDATE wakes the rest of its group and clears their holds. The one numeric image wait left is `PREPARATION_RETRY_SECONDS` (10 s), the one-shot failure backoff of a launch that met a pending image. A RUNNING phase boundary still probes its image afresh. No probe result is cached in a worker process, and rejected candidates never change the shared adapter.

RUNNING GCP rows paused for runner preparation occupy no global VM slot when the active phase has no Batch job or reservation. Admission counts overlapping quota and preparation holds once, while run-group concurrency continues to count the RUNNING trial. A live job or unreleased reservation still occupies capacity.

An idle phase reacquires its VM slot under the same admission advisory lock before resumed placement. The worker commits `runner_preparation_slot_acquired_at` on the active phase before provider allocation; quota and preparation holds carrying that marker remain counted once. A fresh ownership read checks the exact committed phase handle after each checkpoint without holding the job row lock through provider calls. The adapter repeats the existing checkpoint before saving create intent and after that save, immediately before Batch creation, so committed cancellation or ownership changes prevent the create. Cancellation arriving after a create begins uses the existing accepted-job recovery and cancellation path. Image waits and confirmed no-allocation quota waits release the marker without resetting the original placement, quota or preparation clocks. Uncertain provider creates retain the slot for accepted-job recovery and the existing bounded placement lifecycle. Terminal rows hold no capacity. Phase-capacity inspection and serialization belong to the provider adapter; an adapter lacking that optional capability fails preparation if its idle row was deducted from capacity, while ordinary allocated handles remain counted.

A phase preparation failure is committed under the owning workflow fence before provider cancellation. The activity then re-locks ownership before that side effect; a replacement owner prevents cancellation. A later cancelled provider handle is classified as preparation failure only when the durable preparation cause exists.

## Waking and timers (2026-10-30)

A job waits for an event, never on a timer of its own (`CLAUDE.md` Code rule 10). Two
columns on the row hold every reason to look again. `look_at` is the outbox: the
`job_submissions_look_at` trigger (`mark_look_at`, migration `20261030_look_at`) sets it to
`now()` when any writer changes a column `phases.phase_of` reads (`status`,
`cancel_requested_at`, `terminal_status`, `external_ref`, `available_at`, `wait_reason`),
unless the transaction names that row as its own (`ge.look_owner`, set by the owning
workflow's `_owned_session`). `due_at` is the owner's own next look, written only by the
owner (`job_look_later`, `poll_once(arm=True)`, `prepare_wait`): `available_at` backoff, a
quota or placement ceiling, a runner that gave no answer. The dispatcher's `dispatch_wake_due`
pass signals `wake` to each owned row whose `look_at` or `due_at` has come, clears each
delivered value unless a newer one landed meanwhile, and returns the seconds to the earliest
future one. One database `clock_timestamp()` taken before the due scan splits every table's rows
into due (`<=`) and future (`>`), so a row cannot fall between the two reads and leave the dispatcher
with no look; the returned wait is read from a fresh clock and floored at 0, which the dispatcher
raises to its 1 s minimum, so a row that came due during the pass is looked at again. A row another transaction holds keeps its value for the next pass, since waiting
on a job's transaction would stall every dispatcher pass behind it. The dispatcher holds no timer of its own (patch `reconcile-wake-v1`): after a pass,
`_until_next_look` waits for a `wake` signal or the earliest stored deadline, when it runs
only the due pass, and a failed signal keeps its value for the next wake. `JobWorkflow._wait` arms its due
time and then waits on `wake` with no timeout. Since 2026-11-14 the run continues as new once any wait ends,
carrying `last_phase`; the next run binds again (a no-op for the owning chain) and reads `job_state` first, so a
wake that lands on the closing run is still read. A worker that lost its cache replays one wait instead of every
wait since the job began: a queued job had held 1,053 events after 36 wakes. The patch id carries the run's wait
count (`continue-after-wait-v1/<n>`) because `workflow.patched` keeps its first answer per id for the rest of a run:
a run opened before the change answers `False` for every wait it replays, and the next count's id lets it continue
at the first wake a new worker handles.

The commit that gives the dispatcher work wakes it, whichever process or deployment made the
commit (migration `20261207_dispatcher_wakes`). A trigger on `job_submissions`, `analyses`,
`task_qa_sessions` and `trace_groups` sends `queue:dispatcher:<deployment>` on
`ge_worker_queues` inside the writing transaction: a rolled-back write sends nothing, and a
commit that changes many of one deployment's rows sends one notice. A row with no deployment
sends the bare `queue:dispatcher:`, which every deployment hears. Every insert notifies. An
update notifies when:

- a job's `status`, `terminal_status` or `workflow_run_id` changed, or its
  `placement_held_at` went from empty to set (the run gave up its VM slot);
- a job's `due_at` changed to a time not past when the transaction began. A past one sends
  nothing, because its owner writes it back on each wake while a Batch cancel is pending;
- an analysis's, Task QA chat's or trace group's `status`, `execution` or `deployment` changed;
- any of the four's `look_at` was set.

The control worker's `dispatcher_wakes` task listens for its own deployment's subject and the
bare one, and calls `wake_dispatcher` (signal-with-start) on each notice, at start and when its
listener reconnects, backing off only after a failed call. A change those triggers miss asks in
its transaction with `wake_dispatcher_on_commit`, which sends the bare subject as the outermost
transaction commits: the two `preparation_builds` inserts, the `mark_waiting` commit that makes a
row admissible, a group's pause and resume, and a run whose handle moved to holding no VM or whose
runner-preparation slot changed.

A lost notice costs at most one reconcile period (300 s by default, never under 60 s): the
reconcile loop signals the dispatcher itself, and starts the `wake_dispatcher` row
(signal-with-start) only when no dispatcher is running to take the signal. Six waits have no
commit that can notify this deployment, so they end on that signal or any earlier pass:

1. a Studio lane freed in Studio's own screen while a job waits for it;
2. a Studio load lease running out, or the local Docker runner coming back;
3. Temporal refusing a start or a signal during a pass;
4. a row or held-image group locked during the pass, whose holder then rolls back;
5. another deployment freeing a VM slot while this one is at the VM ceiling;
6. a Batch placement past its deadline.

`TIMERLESS_WAITS` is a deprecated marker: histories from before it no longer replay. Every activity heartbeats, and its heartbeat timeout
(`GE_WORKER_ACTIVITY_HEARTBEAT_SECONDS`, default 120) is how a dead worker's step moves to
another process. `services/worker/tests/test_no_per_item_timers.py` lists every timer left in
the worker with the reason it is allowed, one timer per listed function: a second one in it fails.

Image-build launch activities use the process's `TaskShareAuthorizationListener`
connection for committed job cancellation and owner suspension events. The timerless
`WorkerWakes` registry subscribes before each initial cancellation read; each read uses
a short session that closes before the wait. Base-image checks, Docker build and
certification all race the cancellation wait against child exit and a deadline.
An unavailable listener before composition defers the claim without charging work.
Listener loss or worker shutdown after a child starts stops and reaps it. A locked
recheck cancels the job if cancellation or owner suspension committed; the shared spec
stays pending. Otherwise the charged attempt keeps its normal retry budget and original
start time. Exhaustion fails the job and its build spec together. After resubscription,
retried work reads fresh state before waiting. This conversion adds no
reconcile and changes no Temporal schedule or Zero authorization timer. The event
producer and connection lifecycle are described in [Live events](live-events.md).

## Task queues

| Queue | Carries | Served by |
|---|---|---|
| `ge-runs.<deployment>` | workflows and activities for `shared` lanes (gcpbatch) | any worker of that deployment |
| `ge-runs-local-<id>` | workflows and activities for `host` lanes (docker, gke) | the worker on that host |
| `ge-runs-control.<deployment>` | that deployment's dispatcher, housekeeping workflows, gateway cleanup workflow, round registry workflow and their activities | one process per deployment (control lease) |
| `ge-scores.<deployment>` | the score drain workflow and its pass | the `score-worker` container on the main VM, or any process serving `scores` |
| `ge-finish.<deployment>` | `job_terminalize` for `shared` lanes, and no workflow | the `finish-worker` container on the main VM, or any process serving `finish` |
| `ge-dataset-publish` | dataset workflows, image publication, MCP catalogue sync and retained signed receipt storage | catalog worker, without a private signing key |
| `ge-runner-images` | runner-image workflow and signing build activity | dedicated trusted runner-build worker |

In production, Beast serves `ge-dataset-publish` on hosted Temporal.
When a registered upload defers, `DatasetRetryWorkflow` waits on a durable
timer under `dataset-retry-{run_id}`. The parent can close and the worker
can take a release during that wait. The timer calls `dataset_resume_upload`.
Manual resume and the timer share the [same successor](../adrs/adr-0078-dataset-recovery.md).
The [operator checklist](../runbooks/main-vm.md#follow-a-dataset-publication)
explains when to wait, resume or cancel.

An application can append activities to each served scope through
`WorkerRegistration.queues`. Each `QueueRegistration` can also add workflow classes
except on `finish`, which ignores workflows. Both score startup paths use the
`scores` entry. The control worker runs registered recovery steps in order after
`review_runners` and before `human_reviews` in `reconcile_remote_lanes`. A step
that raises an exception is logged and the next step still runs. Cancellation
propagates. This uses the existing reconcile schedule. Setting
`usage_delivery_recovery` runs those steps before `remote_lanes`; unset, there are none.

A shared lane's `job_terminalize` walks every entry of the run's tree on Python threads, so
it runs apart from the workflows that tree would stall. In the terminalize phase `job_state`
names the finish queue (`JobState.finish_queue`, from `ge_core.lanes.finish_queue_for`) and
`JobWorkflow` schedules the step there. A host lane gets None, so its step stays on the host
queue, whose disk holds its tree. `job_poll_once` commits `terminal_status` and returns, so
ingest never runs in a workflow's poll. `job_cancel` stays on the job's own queue, because it
stops a paid VM and must not wait on another worker, and it also stops at the terminal proof,
so a cancelled run's ingest goes to `job_terminalize` too. `job_launch` and
`job_recover_launch` stop at the same proof when a cancel or a recovered handle finds the
run already ended. `phases.phase_of` therefore ranks
terminal proof above a cancel request: a run that ended has no VM left to stop.
The [campaign launch ceiling](platform-gateway.md) uses the same terminal
statuses, terminal proof and cancel intent to identify siblings that
cannot still launch.

`Settings.job_temporal` (`TemporalSettings.for_deployment`) derives the shared,
control, score and finish queues, the dispatcher id and the score drain id from
`Settings.deployment`, and the reconcile workflow is `reconcile.<deployment>` (its row
workflows `housekeeping-<row>.<deployment>`), so any number of stacks (ten
developers and prod) can share one namespace with every run, pass and sweep kept
to its own stack; a startup deletes only its own stale Schedules and the
pre-deployment unsuffixed ones. A job workflow started on an old unsuffixed queue
has no poller after this change, so drain in-flight jobs before deploying it.

`ge_core.lanes.task_queue_for` derives the queue from the lane row. The host
queue's `<id>` is made once and kept in `<runner_work_dir>/.host-queue-id`, so a
hostname change never strands a docker job; `GE_TEMPORAL__LOCAL_TASK_QUEUE`
overrides it.
`WorkerSettings.serves` picks which queues a process polls. Only a process that serves
`host` resolves the host queue, so the hosted VM (`["shared","control","imports"]`) writes no id
file; a host-lane row it sees is left unowned with a warning naming the lane
(`task_queue_for` raises for a host lane with no host queue).

The work-dir flock covers the host queue only (2026-10-05). A worker that serves `control`
takes a Postgres session advisory lock keyed by `ge-control:<deployment>`
(`ge_worker.control_lease`) on its own connection, named
`ge-control:<host>:<pid>` in `pg_stat_activity`. A second holder on any host
refuses before it touches Temporal and names the first, then retries with the
restart backoff, so it takes over once the first stops; a dropped lease
connection drains the worker through `fail_fast`, and it restarts with the schema
faults' backoff, waiting out a lease its old session still holds.

The control holder publishes `runner_preparation_policies` before serving activities and before admission. Publication uses that same lease connection, checks that its backend still holds the lock, and serializes writes with heartbeat and release. Shared workers read the selection and cannot publish their local configuration over it.
Lane readiness reads `runner_contract_checks` for that selected policy. The
policy generation and latest probe claim fence the worker's readiness writes.
A pending check carries neither a digest nor a refusal. A completed check
carries exactly one.
Committed changes to the selected policy or visible check result wake open
lane pickers in that deployment through [Live events](live-events.md).
Startup retries only a failed probe and ends when the control worker stops.

## Deployment scope on job rows

`job_submissions.deployment` names the stack that owns a row, stamped from
`Settings.deployment` (`GE_DEPLOYMENT_NAME`, else `environment_name`; revision
`471a1b2c3d4e` backfills `local`). The start pass, cancellation delivery, orphan
reconcile, admission claims, the host-lane running count, the gateway cleanup's job routes,
the start-time retry drain and image-build recovery act only on their own deployment's rows,
so a localhost that shares the production database never starts, releases or
claims a hosted row. A job workflow that reaches another deployment's worker
ends `stale` at `bind` without acting. A retry or run-group replacement keeps
its source row's deployment, whichever stack creates it. The VM ceiling stays global. `ge-ingest retag-deployment
--from --to [--dry-run]` moves rows between stacks at cutover, and refuses while
any source row is still pending or running, or is a finished image build whose
progress the source has not sealed, since that work is the source stack's; drain
first. The remote-lane reconcile stays global on
purpose: both stacks share one Batch estate.

## Reconcile loop

One long-lived workflow per deployment, `reconcile.<deployment>`, runs every housekeeping row.
`ReconcileWorkflow` loops on one timer at its shortest row's period, 300 s by default. Each iteration starts the rows whose
period it crossed since the previous iteration (`ReconcileRow(row id, every_ticks, method)`;
`every_ticks` rounds down, so a row never runs less often than asked, and a late wake loses no
period) as `HousekeepingWorkflow` children (id `housekeeping-<row>.<deployment>`, parent close
policy abandon), all in one workflow-task round trip, and the loop awaits none of them. Each started child
gets a done callback that reads its exception and logs a failure delivered while the parent run is open
at WARNING, preventing the SDK's unretrieved-child ERROR for that failure without another asyncio task.
The callback ignores both asyncio task cancellation and Temporal child cancellation, which the SDK
delivers as `ChildWorkflowError` with a `CancelledError` cause.
After the parent continues as new, an abandoned child's failure does not reach the closed run or carry
into the new one ([Temporal child workflows](https://docs.temporal.io/child-workflows)); that late failure
gets no warning from the old parent. A row still
running refuses its second start and is skipped, so a slow row never delays another. Once per
`remote-lane-reconcile` period (300 s by default) it also signals the dispatcher directly; a signal that finds no
dispatcher fails `ExternalWorkflowExecutionNotFound`, and the loop then starts the
`wake_dispatcher` row, which starts one. The loop reads no database. It continues as new every
`iterations_per_run` (40, about 3 hours 20 minutes at 300 s, lowered from 180 on 2026-11-23 after the
2026-11-20 deadlock at event 1577) iterations or when the server suggests it, carrying the last
tick in its input, so a run's history stays near 650 events (16 in an iteration that starts one child and
signals the dispatcher, measured 2026-12-07; it was near 2,500 at 180). The lower count also ends the run once it is reached
(`reconcile-adopt-iteration-bound`, one marker, and only on that tick), so a deploy does not
leave the loop to finish the range it started with. A `configure` signal
sets the bound from its next tick, so a run already open at 180 ends at the new 40 on its next
iteration. The patch id is `reconcile-bound-from-configure/<tick>`, one per consumed configure:
Temporal memoizes a replayed answer per id for the whole run, so a single id would replay a
pre-patch configure's `False` onto a later live one. Histories recorded before
`reconcile-bound-from-configure/<tick>` keep that start bound until
`reconcile-adopt-iteration-bound` ends the run at the new count, and a run still
under that count continues until it reaches it. Startup signal-with-starts it with
id conflict policy use-existing: the first start creates it, a later one only delivers a
`configure` signal with the current registry and tick, so a deploy that adds a row reaches the
running loop without restarting it and a second start is a no-op. A worker restart changes
nothing: the loop is a workflow, so it resumes on whichever control worker polls next. Its code
is long-lived like the dispatcher's, so a change to its commands needs a `workflow.patched`
branch (`test_the_loop_recorded_on_a_local_server_still_replays` replays a recorded run).
Measured on the local server (`ge-polling-rt-worker` tick-cost script, Temporal CLI 1.9.1, Server
1.32.0), a tick costs 3.1 persistence writes and 5 history events here against 6 to 8.6 writes
and 5 events plus the Schedule's own wake-up when a Schedule started a new workflow each time;
a child costs about 8 writes and an activity 4 more. The old 21,000 daily child estimate
included 8,640 starts from the removed 10 s batch-status row. An owner who needs lost-notice
recovery adds a `Sweep(row id, cadence, method, kind, reason)` line to `schedules.housekeeping`
and a `JobService` method (or one on `JobActivities` named in `_ACTIVITY_SWEEPS`); a test fails
when a method does not resolve.

Every row names its `kind` (since PR 35a, 2026-11-17) and gives a one-sentence `reason`; a row
with no kind or a blank reason cannot be built. `schedules.Kind` is a flag set with three members:
`OWN_EVENT` (a message this system's own write should have delivered; the row re-sends or repairs
it), `OUTSIDE_SYSTEM` (a system that sends no message) and `KNOWN_TIME` (a lease or expiry, Code
rule 11). A row holding work of two kinds names both until a later PR splits it.
`test_the_rows_that_are_a_clock_over_our_own_event_are_the_listed_ones` holds the exact list of
`OWN_EVENT` rows, so adding one fails the test until someone lists it on purpose; each PR that
removes one shortens the list.
`JobActivities.housekeeping` writes one INFO line per run, `housekeeping row=<method> ms=<n>
result=<value>` (`result=error:<ExceptionType>` when the sweep raises, and the error still
reaches the workflow), so a row's cost can be read from the log. Since 2026-11-17 the rows
listed below keep that prefix and add fields after `result=`:
first the counts that scale the row, then each step's milliseconds. `timed_row` and
`ROW_FIELDS` in `pass_timing.py` write them from the same kind of tally the rebuild pass
keeps, and every other row's line is unchanged.

- `recover_local` (legacy standalone history; folded into `remote-lane-reconcile`): `held`
  (the oldest held row of each run group), `deleted` (deleted-row workflows woken) and
  `woken` (workflows signalled), then `revoked_ms`, `exited_ms` (post-reap local exits when
  the worker serves `host`), `deleted_ms`, `held_ms` and `wake_ms`.
- `sweep_batch_status`: legacy fields for an already-open history: `held` (the oldest held
  row of each run group) and `woken` (workflows signalled), then `revoked_ms`, `exited_ms`,
  `deleted_ms`, `held_ms` and `wake_ms`. New runs do not start this row. Until 2026-11-27
  the sweep also ran the Batch look, and its line carried `live`, `listed`, `due`,
  `batch_rows_ms`, `batch_list_ms` and `batch_marks_ms`, which now appear only on the
  reconcile's line.
- `register_completed_rounds` (since 2026-11-27 a `RoundRegistryWorkflow` pass calls the
  activity, not a row; see Round registry): `datasets` (marked datasets registered) and
  `rounds` (complete rounds checked), both 0 on a pass with no marks, then `datasets_ms` (reading
  the marks and
  each marked dataset's task count) and, summed over the datasets, `lock_ms`, `rounds_ms`
  (the complete-round aggregate), `stored_ms`, `apply_ms`, `flush_ms` and `commit_ms`.
  Until 2026-11-27 the sweep also ran the one-day re-key, and its line carried `trials`
  and `rekey_ms`; each job worker start now logs `re-keyed recent trials read=N moved=N ms=N`
  (`okf/runbooks/worker-loop.md`).
- `reconcile_remote_lanes`: the deployment's single reconcile, running isolated steps
  (`local_recovery`, then `remote_lanes`). Logs `held`, `deleted`, `woken`, `lanes`,
  `active`, `known` (matched rows from the lazy lookup over listed non-active ids, 0 when
  idle), `live` (this stack's running Batch rows looked at), `listed` (Batch jobs read, one
  by name for each of those rows whose handle names a live job; a job Batch no longer has is
  not counted) and `due` (rows marked for a look) from `mark_batch_looks()`, which also
  counts a job that ended or is gone, `usage_closed` (since 2026-12-24, STA-858: job attempts
  the `usage_close` step closed and committed in this pass, 0 when it closed none, also while
  `GE_WORKER_USAGE_CLOSE_ENABLED` is false; the terminal ack's closes are not counted, nor is
  any attempt whose close row another writer wrote first), then `revoked_ms`, `exited_ms`,
  `deleted_ms`,
  `held_ms`, `wake_ms`, `publish_ms`, `lane_rows_ms`, `lane_reconcile_ms` (each lane's own
  `reconcile`, which for GCP Batch lists only `LIVE_STATES` jobs across candidate regions
  concurrently and prefix-filters reservations and secrets), `batch_rows_ms`,
  `batch_list_ms` (reading the running rows' jobs by name, concurrently; the step kept the
  name it had as one list call), `batch_marks_ms`, `cloud_run_ms` and `refinements_ms`.
  Since 2026-11-19 each lane's active read commits before its `reconcile` runs, so no
  database connection idles in an open transaction during its provider calls.

The steps do not overlap, so `ms` minus their sum is the time spent outside them. A step
that raises still shows its time, and the counts show what was counted before the raise.
Timing adds no query or remote call, since each lap wraps code the row runs anyway. The
reconcile tick starts no row whose last run is still going (`_start_row` returns 0 on
`WorkflowAlreadyStartedError`) and queues nothing, so a row that runs longer than its period
runs less often than its period says.

`schedules.housekeeping(settings)` lists the rows: `remote-lane-reconcile` is unconditional
and runs every `max(reconcile_interval_seconds, 60)` seconds when the value is positive, or
every 300 seconds when it is 0. At 0 its remote-lane step skips all provider scans while its
local-recovery step (revoked, local-exit, deleted-workflow and held-head recovery) still
runs. Since 2026-10-30 the remote-lane reconcile also
wakes rows whose Batch job changed with no event received, logging `batch event missed`
for the `ge/missed_events` metric when a job's state moved and its latest status event (its creation when it has none) is over `EVENT_DELIVERY_SECONDS` (120 s) old on
a stack reading that subscription. The weekly vault orphan sweep (`secret-gc`) was removed
on 2026-12-07 (STA-576; see Gateway cleanup), so the reconcile is the only periodic row left. The trigger renewal (`plugin-trigger-renew`) is retired into `ge_worker.plugin_triggers.trigger_renewals` on `QUEUE_CHANNEL` (one loop per plugin at its `RENEW_AT_KEY` deadline, with `JobService.renew_plugin_triggers` kept callable for open `HousekeepingWorkflow` runs). Note that
`workos-identity` is retired (STA-577). Since STA-1061 slice 1.15 its work exists only in
a build that signs people in, which registers a control-worker startup pass
(`identity_startup`), the `workos_deletions` and `workos_revocations` steps of
`remote-lane-reconcile` (`identity_recovery`) and an `invitation_expiries` consumer
(STA-1057) deleting expired `people_invitations` at their stored `expires_at`; its webhooks
refresh profiles and invitations on change. Also,
`campaign-reconcile` is retired into startup plus `remote-lane-reconcile`'s `campaigns`
step (deadlines live in `campaign_expiries` and follow/publish asks in `campaign_follows`),
and `harness-release-sync` is replaced by a control-worker startup pass and on-demand refreshes; its activity remains for open histories. `orphan-reconcile`, `usage-close`, and `review-runner-relaunch` are folded into
`remote-lane-reconcile` (`okf/architectures/review-runners.md`). The round registry has no row
since 2026-11-27: a commit that marks a dataset asks `RoundRegistryWorkflow` for a pass (see
Round registry). The compute usage, display preparation and CLI listing
consumers have no row since PR 35a (2026-11-17): each ask's own insert sends its consumer's
notice, the consumer drains what waits at start and after a reconnect, retries a failed pass on a
backoff that doubles with no ceiling, and the next ask ends a long wait. The gateway-sync
consumer has no standalone row since STA-204: `remote-lane-reconcile` runs `wake_gateway_sync_asks`
as an isolated step before `remote_lanes`, since its failure wait ignores ask notices on purpose
(`okf/architectures/live-events.md`). The score drain has no row since PR 04a
(2026-11-17): a start signals a running drain for one more pass, a failed start retries the
process's start pass, each process asks once at start while a change waits, a failed
pass waits and runs again, and the run continues as new when the server suggests it, since
an ask adds history without a pass (`okf/runbooks/worker-loop.md`). The automatic-retry sweep
has no row since ticket 35c1 (2026-11-18): each failed job's `job_finish` decides its own retry.
Since ticket 2272-polling-findings (2026-11-19) a call that names its sources locks their run
groups, then their current-execution rows, then the source rows, each sorted and none with
`skip_locked`. The decision therefore waits in Postgres for a holder to commit instead of reading
the rows again on a timer. Each of those three lock waits has a 2 s `lock_timeout`. A wait
that runs past it fails the step after the earlier steps' commit and before the trial copies and
reviews, and the activity's retry (no attempt cap, 2 s doubling to 1 min) runs the step again.
The writes that follow those locks wait with no timeout. At start, a control worker drains the
failed sources no `finish` decided, which come from before the move or from a workflow that ended
first. Its batches skip locked sources and decide the others. Once nothing else is due, a call
names the skipped sources, up to a batch's source limit, and waits for their locks the same way.
A wait past the timeout is a failed batch the drain backs off on; a skip-locked batch then decides
the sources whose locks freed and holds the rest for the next waiting call. The failure backoff
resets only after a call that leaves no source held, so the drain waits longer after each timeout
on a lock that stays stuck. A candidate another call decided first is no longer due. A call reports
it in `decided_elsewhere`, never as its own decision, and the drain counts it as progress. A supervisor restarts a failed drain, and a restart resumes unfinished
work. The existing deployment orphan reconcile also checks failed
retry-eligible jobs with undecided current slots: a workflow that is no longer running loses
its owner, and the dispatcher starts a new one to finish it. The drain logs completion counts,
progress past held sources and persistent failures; the reconcile logs terminal rows seen and
released. The worker runbook gives an on-demand query for undecided sources. The live-preview
sweep has no row since ticket 35c1 either: a worker that starts a preview watcher for a host-lane job
(`docker`, `gke`; `gcpbatch` ships its output to its bucket, so its worker keeps no entry, task or
wait) also starts one wait on that job's `job:<id>` subject. The job row's own insert, delete and status
triggers send that subject on `ge_live_changes`; each notice, and each listener drop or reconnect,
reads the row, and a row that is no longer running with no terminal status, or is gone, retires the
watcher. After a failed read of the row, the wait reads it again on the next notice, listener drop
or reconnect, or after backoff, whichever comes first. A failed retirement retries after backoff
without reading the row. A new notice, listener drop or reconnect ends that backoff, and the wait
reads the row again before the next try. Both use one backoff, which doubles up to the existing job-step retry interval and
starts over only when a read finds the row live again. A worker that retires its own watcher ends its wait. Startup deletes every per-row `HousekeepingWorkflow` Schedule of its
deployment (and the unsuffixed pre-deployment ones, and any `ReconcileWorkflow` Schedule), and a
sweep the settings turn off is not in the loop's registry, so it stops. The task-runtime index sweep is retired:
import stamps `runtime_index_revision`, and a revision bump runs `ge-ingest task-runtime-backfill`
(`okf/runbooks/dataset-image-readiness.md`).
CLI listings use a control-worker consumer when `cli_model_listing_enabled`
is true or the worker owns an isolated loopback `ge_test_dev_<user>` database.
Each of its `cli_model_listing_concurrency` (2) lanes subscribes to
`queue:cli-model-listing` on the private `ge_worker_queues` channel before reading
`user_cli_models.requested`, drains pending requests at startup and after listener
reconnect, and calls the existing `list_cli_models` writer for one request at a time
(2026-11-18). Beside the drains, its one start pass
(`request_stale_cli_lists`, 2026-11-17) queues each model-list group the baked CLI
has not yet tried, retrying until it passes once; no drain waits on it (2026-11-18).
It also queues each public-provider key unless already pending or tried since the
same start pass began, using one database timestamp across retries (STA-230).
SQL insert, delete and `requested` changes notify at commit; this covers credential
registration and replacement, Refresh models, lease claims and completed results.
The consumer waits without holding a database session. An empty queue has no timer;
a pending lease sets one timer for its actual earliest expiry. Failed database
operations, including a locked ready row, back off from one second, doubling with no
ceiling; no registry row wakes the consumer, and the next request's notice ends a long wait.
Claims select eligible JSON requests before the row limit, retain `SKIP LOCKED`,
ten-minute leases and the two-attempt timeout, and keep the existing credential
refresh, revocation, secret-rotation and last-good-list rules. No stored-list TTL
scan runs. Startup removes the retired 30-second CLI Schedule; `list_cli_models`
remains callable for existing housekeeping histories. The dispatcher's periodic full pass
is gone: the registry rows are the one bounded recovery reconcile Code rule 10 allows.
The retired `gateway-sync-asks`, `image-build-progress`, `campaign-reconcile`, `orphan-reconcile`,
`usage-close`, `review-runner-relaunch`, and `human-review-repair`
rows now run as isolated sequential steps inside `remote-lane-reconcile` at the reconcile interval
(300 s default), starting with `wake_gateway_sync_asks`, then `local-recovery`,
`recover_image_build_progress`, `reconcile_campaigns_residual` (one
read-only 7-arm `EXISTS` query when idle, covering live/unpublished campaigns, stale cells,
deleted-trial/lost carries, missing verdicts, and overdue starts/claims past 15 minutes as an
expiry fallback if `campaign_expiries` lost `LISTEN`), `reconcile_orphans`, `close_usage_attempts`
(no-op when disabled; one read and zero commits when idle), `wake_run_end_events` (no-op with
no refinement service named; one read when idle), `date_closed_accounts` (one delete that
finds nothing and two reads when idle), `wake_data_removals` (no-op where `sends_to_refinement`
is false; one read when idle), `remove_kept_workflows` (one read when idle), `maintain_activity_counts`
(one read and zero commits when idle; otherwise folds `activity_in_flight_deltas` into
`activity_in_flight_counts` and prunes `activity_launch_buckets` past 30 days), remote provider scans,
`relaunch_review_runners` (no-op when unconfigured), and
`prepare_human_reviews`,
while control workers run one full `reconcile_campaigns()` pass asynchronously at startup: `JobService.finish`,
retry evaluation, and `claim_and_launch` commit primary review preparation and terminal build
progress sealing on the finish event, leaving only residual recovery for the reconcile step.
`prepare_human_reviews` combines outstanding captured work with the full selector.
The latter takes tasks with a job finished after their `review_prepared_at`, a
retry decision settled after it, a launch joining a scope that already has a
round, or a task whose scope has any round with outputs still publishing
(`publishing` in `services/worker/src/ge_worker/human_reviews.py`; the API's unchanged check
reads only the latest round via `_collection` in
`services/api/src/ge_api/services/human_review_access.py` and `_unchanged` in
`services/api/src/ge_api/services/human_review_preparation.py`; `limit=25`),
doing one bounded read
when idle and never changing a job outcome. A launch joining a round or a change
to its comparison can require preparation while a job runs. The worker waits for
the finish event or the existing reconcile and sets no per-item timer.

The 10 s `batch-status-sweep` schedule was removed on 2026-11-27. Before this change, a
settings revoke canceled queued plugin rows but requested a dispatcher pass only when it
marked a live Task QA chat; probe rejection marked local chats and requested a pass only when
one was marked. Now both paths mark this deployment's launched plugin runs and Task QA chats,
cancel every queued plugin run on the credential, on every deployment, and request a dispatcher
pass after commit even when no chat was marked. Probe rejection commits the revocation and its
chat marks on its own connection first, then cuts the runs in a second transaction
(`credentials._cut_runs`) that takes only the rows no other transaction holds (`FOR NO KEY
UPDATE SKIP LOCKED`, the cancel's own lock): a held unlaunched run is refused at launch, a held
launched one is cancelled by its owner's reconcile, and a failure there is logged without
undoing the revocation. A writer cannot signal another deployment's workflows. A run it cancels
there gets a `look_at` from the status trigger, and the same commit notifies that deployment's
dispatcher, whose pass wakes it. Its Task QA chats, and plugin runs no write cancelled or
marked, wait for `remote-lane-reconcile` (`JobActivities.reconcile_remote_lanes`), which
runs `recover_local` (`mark_revoked_runs` for its own deployment, then the `exited`,
`deleted` and `held` steps, signalling what they find) as an isolated step before
`JobService.reconcile_remote_lanes`, so a scan that is failing or disabled holds none
of those steps back, and later ER-5 slices fold into the same step list. It runs every
`reconcile_interval_seconds` (300 s by default and when set to 0, never under 60 s); a run
still open at a tick is not started again until it ends, within its activity's 30-minute
limit and heartbeat timeout. The legacy `recover_local` and `sweep_batch_status` activities
remain callable for already-open histories; no registry row starts them. Analysis
deletion and benchmark deletion signal exact PluginRun or Task QA workflows after commit,
concurrently; the benchmark-deletion service deletes its Task QA rows with `RETURNING` and
gives its route the workflow id of each `starting` or `running` one, including a generation the
dispatcher commits during the deletion. The next activity read sees a missing row and ends that
workflow. If a signal
fails, `remote-lane-reconcile`'s open-workflow-versus-row check signals it at its next run. Its
`held` step wakes one oldest held row per group.
Until `zombie-fence` provides a post-reap event, its `exited` step marks and wakes local
rows whose last runtime member was reaped; it runs only where the worker serves both
`control` and `host`. Production serves no local runner on the control plane. Batch
status changes with no message are still found by the remote-lane reconcile
(`two-vm-gcp-batch.md`, State changes arrive as events).

Four writes that end a person's or credential's access set `look_at` on the live rows each
reaches that this stack owns (`deployment`), in the write's own transaction
(`access_looks.mark_access_looks`, which asks for a dispatcher pass at commit). A write
marks no other stack's row; a foreign run a revocation cancels gets its `look_at` from the
status trigger, and the same commit notifies its owner's dispatcher, whose pass wakes it. The
four writes: a tombstone page marks the plugin runs and Task QA chats its
deleted accounts submitted, own or pay for; a credential revoke marks the plugin runs and
chats using that credential; a plugin settings save marks the chats on that plugin; a role
change marks the chats that user owns. Probe rejection marks chats in a savepoint on its
independent connection, so a locked chat stays unmarked and the revocation still commits, and
marks its plugin runs in the second transaction that cancels them; both commit apart from the
request, whose refusal rolls its session back. `plugin_run_poll` stops a run when its row is no
longer queued or any launcher or payer is inactive; credential revocation cancels its row,
and its credential health is otherwise read at launch. Direct database edits bypass these
event writers, and the owner's reconcile finds only what `mark_revoked_runs` reads (a revoked
credential, an inactive launcher or payer, a refused chat), up to 300 s later by default; use
the supported write paths.

A plugin run or Task QA generation only waits while its row is live: `queued`, or `starting` and
`running`. Events and the Cloud Run reconcile match only those rows, so a poll that finds a row
past them, or gone, cancels the execution and ends the wait, and `finish` raises until Cloud Run
reports the stop, retried by Temporal.

Local supervisor and surviving-runtime exits set their row's `look_at` from kernel exit events
(`watch_supervisors`), and a `host` worker adopts every running local row once at start
(`wake_exited_beside`), adopting each row off the event loop after its read session closes.
`_local_runners` is empty when `host` is not in `WorkerSettings.serves`. Until ticket
`zombie-fence` provides a post-reap event, `remote-lane-reconcile`'s `local_recovery` step and legacy histories'
`mark_exited_supervisors` step wake rows whose supervisor is dead, re-waking on every pass a
row whose runtime is still live under an armed waiter. `live-events.md` item 9 describes the
waiters, startup adoption, staged publication recovery and this step in full.

## Errors and history

The activity boundary raises `ApplicationError` with a scrubbed message and the
exception's type and no cause chain, so provider text with a credential never
reaches history; a `StaleRun` is non-retryable. A `WorkerFailFast` inside an
activity drains the worker. Schema faults and a lost or still-held control lease
restart its interpreter with bounded backoff; other fatal faults exit 1. No queue is polled with a mismatched schema. Payloads
carry identities and non-secret facts only. A recorded history
(`tests/data/job_workflow_history.json`) is replayed on every test run.

Local-lane image staging runs in the worker's launch, and its `LocalImageUnavailable`
(including `ImagePlatformUnavailable`) fails the job as `environment_image_unavailable`
without retry (`ge_worker.service`); no workflow or activity contract changed.

Every Worker, the job worker's and the orchestrator's, runs workflows with `WORKFLOW_RUNNER`
(`ge_api/temporal_client.py`), which passes `ge_core`, pydantic, `pydantic_settings`, `dotenv` and `ge_worker.settings`
through the sandbox so a new run does not re-import them on the event loop; that re-import caused the `TMPRL1101` deadlocks of
issue #1075 (`okf/runbooks/worker-loop.md`, Workflow sandbox).

## Server

Self-hosted open-source Temporal 1.31.2 on the `ge-dev-temporal` VM, with
history and visibility in `temporal` and `temporal_visibility` on `ge-dev-pg`
through the Cloud SQL Auth Proxy (IAM login), which resolves Google's APIs through the
VM's own resolver: Tailscale joins with `--accept-dns=false`, because on 2026-10-03 a live
migration wedged `tailscaled`, whose MagicDNS was then the only resolver, and the proxy
lost `sqladmin.googleapis.com` until DNS was restored. Namespace `ge-dev`, 30-day
retention. The frontend requires mTLS: the API, worker and orchestrator connect
through `ge_api.temporal_client.connect_temporal`, which presents the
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
The [scheduler](run-submission.md) can replace one ungraded setup record before
agent execution. Completed trials and packed jobs keep their existing protections.

An agent error whose reward Harbor's error policy table counts (an exhausted budget such as
a timeout, or a refusal; never a non-zero exit, issue 1863) with completed, error-free
grading retains its earned score. Ingest clears the effective error, so the worker keeps Harbor's successful
terminal result; proven no-model-call and incomplete-grader attempts still fail.
A timeout the verifier left with no reward at all scores 0 at ingest; Harbor exits
non-zero for it, so the worker's `_promote_graded_agent_errors` ends the job `succeeded`
once a trial counts and not every attempt failed (`jobs_with_every_attempt_failed`; a mixed
job promotes), before usage reconciliation reads the status.

See [run submission](run-submission.md) (its "Where run files live" section maps which
bucket holds a job's trees, wheels and `jobs/` state), [outcomes](run-outcome-classification.md),
and the [worker runbook](../runbooks/worker-loop.md).

Historical Skill2Env conversions retained phase objects outside the Harbor run
purge. Existing artifacts remain under the plugin prefix and their runner wheels
in shared CAS; the retired path launches no new conversion phases.

## Signed runner publications (2026-10-01)

API startup binds publication consumers to the configured trusted Temporal
authority before capability probes, without starting a build or workflow.

`RunnerImageWorkflow` prepares clean committed runner snapshots on
`GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE` (default `ge-runner-images`), which must
differ from the dataset queue. `RunnerPublicationWorkflow` stays on the dataset
queue, whose only worker is the orchestrator on `beast`. Launches and the builder read its receipt from the workflow's history, which needs only the Temporal server, so a `beast` outage cannot hold a launch at this receipt check. The submit-time image liveness probe, when `api.image_liveness_via_dataset_queue` is on, still runs on that queue and fails open after 30 seconds. Its v2 structured result and the retained receipt
both require an Ed25519 builder signature verified against a public PEM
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
account. Signer boot fetches its two existing Secret Manager halves at explicit matching versions before taking work.
The existing signer preflights its per-host provider and recovery subscriptions
before starting the Temporal worker. Each submitted build routes provider events
to its host's topic; the configured build identity can also publish there, so
notices wake only registered owners, which read authoritative provider state.
The worker publishes lower-trust hints on `ge-runner-build-recovery`. Recovery
hints wake only active owners, never write sidecars and coalesce into one wake
per 300 seconds per signer. Each ingress has its own flow control; recovery
permits one outstanding message. An early hint waits on one one-shot deadline;
idle recovery creates no timer or reads. Provider hints create no sidecars and
coalesce into one active-owner wake per 300 seconds.
Generation-fenced GCS intents survive subscriber loss and activity retries; registered owners snapshot after notifications,
reconnect and the existing estate reconcile's shared recovery hint. This adds no
signer database access. The [worker runbook](../runbooks/worker-loop.md) records
the recovery budget, deadlines and producer-first rollout.
Cancellation of an uncertain create first looks for the exact accepted build
without depending on subscriber availability, then keeps its existing uncertainty
wait if still absent. Signer Cloud Build settings, the recovery topic and the event
stack's `project_id` must name the same project.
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

## Skill2Env conversion retirement

The worker no longer launches or reconciles Skill2Env conversion jobs, performs
phase-specific authentication rotation, or imports generated results. Migration
`0fe4b2a49b67` fails pending and running `skill2env_generate` rows and blocks new
ones. The retained Skill2Env tables, privacy triggers and receipt guards protect
existing generated tasks until the later table drop; see the [lifecycle note](skill2env-authoring.md).
Ordinary lane registration, admission, reconciliation and image preparation
remain on the shared path.

## Studio settings reservation (2026-10-07)

API-initiated Studio loads reserve the endpoint before waiting for running trials.
The worker admission pass holds new jobs on that endpoint until the reservation
clears or expires. The shared admission transaction lock serializes reservation
creation with count-and-claim. Endpoint lock acquisition is nonblocking under this
lock; DNS, secret lookup and model loading run in the background task.

## Inline submission controls

The web forms group existing inputs under Agent, Grading and Execution. These are presentation groups; the submission payload and workflow admission remain the same for Docker and GCP Batch. See [run submission](run-submission.md#inline-launch-presentation).

## Read latency (2026-10-11)

Run-group page queries now batch target settings and read only retained eval
summaries ([run-group read cost](run-submission.md#run-group-read-cost-2026-10-11)).
This changes API projection work; workflow dispatch, queues and worker capacity
retain their existing configuration.

## Task QA session generations

The deployment dispatcher also starts `TaskQaWorkflow` for queued conversations.
A generation-fenced capability authorizes the Cloud Run plugin job's broker calls.
The workflow looks at the execution once per `wake` signal (`task-qa-timerless-v1`,
a deprecated marker now) and, under `task-qa-credential-expiry-v1/<waits>`, arms one
one-shot `wait_condition` deadline at `Seen.expires_at` when the session's credential expires
and is never refreshed (a `SUBSCRIPTION_REFRESH` sign-in, which each launch refreshes, arms none)
(re-armed only if `expires_at` changes, evaluating `credential_health` at
`max(datetime.now(UTC), workflow_now)`, and woken once at control-worker startup by
`wake_expiring_sessions_beside` so open pre-deploy runs adopt the deadline). The execution's audit entry on `ge-run-events`,
the reconcile's execution listing, a status or generation change on the session row, or a
supported write that ends its access (tombstone, credential revoke or probe rejection, plugin
settings save, role change) sets `look_at` and asks the owning dispatcher after commit. The
credential writer marks only its deployment's rows; each deployment's `remote-lane-reconcile` row
also marks and wakes its own rows when another stack revokes their credential. The removed
batch-status row is not part of this path; the legacy activity remains for already-open
histories. It stops revoked runtimes and cleans its secret; late generations cannot update
their replacement. Native checkpoints allow a new generation after the ten-minute idle
timeout. See [Task QA](task-qa.md).

## Compute usage metering (2026-10-18)

Usage closing (`close_usage_attempts`) runs as an isolated step of
`remote-lane-reconcile`. It returns zero when `usage_close_enabled` is false. When
enabled, the idle step reads only the index of jobs marked for usage recovery and
commits nothing. The `ge-billing` Cloud Run job runs the bill import and the usage
split. See [compute usage metering](compute-usage-metering.md).


## Long job steps outlast Batch's longest job

`JobWorkflow`'s `_LONG` step timeout (launch, poll, preparation) is 16 days since 2026-10-29,
up from 24 hours: Batch queues a job up to 2 days and runs it up to 14
(cloud.google.com/batch/quotas), and a 20 h task's poll crossed the old clock. The step still
rebuilds from the row and heartbeats every 2 minutes, so a dead worker is noticed by the
heartbeat, not by this timeout.

## Analyze board rebuild

`AnalyzeBoardRebuildWorkflow` (id `analyze-rebuild-{kind}-{owner}`, control queue, started with `USE_EXISTING` and an `ask` signal) rebuilds one benchmark's or dataset's stale Analyze boards. Its activity `analyze_rebuild_pass` runs `rebuild_benchmark` or `rebuild_dataset`, each board in its own commit, and returns whether a mark arrived during the pass; the workflow stays open for a 30 s gap (`REBUILD_GAP`, behind the `analyze-rebuild-gap` patch), runs another pass if a mark or an ask arrived, and continues as new when the server suggests it (`is_continue_as_new_suggested`, read before each pass and gated per pass by the `analyze-rebuild-suggested-hand-over/<n>` patch), or when its own history passes `HISTORY_BOUND` (1,000 events, checked with `get_current_history_length` beside it and gated per pass by the `analyze-rebuild-history-hand-over/<n>` patch, added 2026-11-23 after the 2026-11-20 incident, so a run fed many asks hands over without waiting for the server's suggestion). An ask adds history events and no pass, so the pass count alone did not bound a run: on 2026-11-15 one owner's run reached 17,705 events and 1,199,793 bytes, with workflow tasks of 6 to 11 s. The next execution opens with a pass, so it answers an ask, or a run-finished ask, pending at the hand-over. An ask that says a run finished ends the gap at once. A pass starts no analysis: Analyze runs only when someone starts it (2026-11-21). Its timers are the gap, a batching wait after an event, and a failure-only backoff (2026-11-16): a pass in which a board or model setup failed raises a non-retryable `AnalyzeRebuildStepFailed` after its listing refresh, a pass out of tries fails alike, and the workflow then waits 30 s, twice as long per failed pass in a row with no ceiling (past the longest timer Temporal holds, a protobuf Duration that 35 failures in a row pass, it waits for an ask alone), reset by a clean pass and ended by an ask, with the count carried through continue-as-new (`failed_passes`, behind the `analyze-rebuild-failed-pass-wait` patch). The wait is `wait_after_failure` in `workflows/retry.py`, which the score drain shares since PR 04a, and since then a cancel during a pass ends the run instead of counting as a failed pass. A run open across that release read the patch as absent at its start, so it adopts the wait at its first live failed pass instead (`analyze-rebuild-failed-pass-wait/<n>`, a patch id per pass), and an older history whose pass failed still replays the failure it took. A write that marks a board (a job end, an edit, a publish or a removal's commit), a run's end, or a process's start pass for an owner whose start was lost starts it (`start_analyze_rebuild`); no read does. `okf/architectures/analyze-board.md` has the rules. A run whose history grew too large to replay, such as one begun before the server-suggested hand-over, keeps timing out its workflow tasks with no pending activity. An operator terminates it by workflow and run ID as `okf/runbooks/temporal-server.md` (Operating jobs) describes, and the next ask starts a fresh run.
## Gateway cleanup

`GatewayCleanupWorkflow` (id `gateway-cleanup.<deployment>`, control queue, started with `USE_EXISTING` and an `ask` signal) cleans what finished runs and revoked logins leave on the gateway and in the store. Its activity `gateway_cleanup_pass` (`JobService.run_gateway_cleanup`) reads pages of 50 rows (`RELEASE_PAGE`, a chunk size, not a cap) until a page does nothing, in this order: the judge and hosted seat routes of finished jobs ended, the key routes of refinement jobs nobody finished in 16 days ended (`expired_refinement_route`), job keys revoked (a finished run's; a running job keeps its key after its login's revoke, and so its login's entry), plugin-run and conversation keys revoked (ended routes only), login entries deleted (`sweep_stale_login_models`), revoked log contexts purged (`purge_revoked_job_log_contexts`), secrets no row names deleted (below). Keys go before entries, so an entry is deleted only after the keys that named it are released. A refused version is skipped for the rest of the pass, so rows behind it can still be cleaned. The activity returns refusals by stored route key, mint, login registration, redaction context or secret. The workflow gives each version a 30 s first retry and doubles that version's delay on another refusal. An ask runs new eligible work along with due versions and preserves later deadlines. The activity request sends each known version once, in either the waiting or due set. A deadline alone selects due versions and stale login entries that those key releases unblock. A due version that is locked stays pending for another ask. Each deadline belongs to one deployment's cleanup workflow. The workflow ends when no refusal or ask remains and continues as new on the server's suggestion, carrying pending asks and deadlines. Histories on the previous activity contract replay their old passes and waits before adopting versioned retry at a live pass. A write that leaves gateway work asks once its outermost transaction commits: `request_gateway_cleanup` marks the session, the `after_commit` hook in `db/session.py` starts the workflow, and a rollback clears the mark. The writers are `JobService.finish` and `release_gateway` (only for a job with a key, judge or seat route), a plugin route's release, and a credential's refresh, key replacement and revocation. A live probe's rejection revokes on its own connection and starts the workflow directly (`start_gateway_cleanup`) once that commits, since its request then rolls back. A failed start is logged and retried on a doubling wait, and each process's start pass asks once more, so an ask lost with its process is made up at the next one. Since STA-766 the orphan reconcile asks again only when one read finds a row the pass would take: an idle tick starts no workflow. The read fails open, so a read that errors still asks. It names the judge and seat routes of this deployment's finished jobs, their unreleased job keys, and unpurged revoked log contexts; a worker that holds a gateway lifecycle also names ended plugin keys and the stale login entries of its own gateway, which are the only rows that pass can reach. The per-tick budget, the in-memory backoff map and the housekeeping rows that did this on a timer are gone; the persisted `release_attempts` and `release_error` and the one-time ERROR escalation stay, so the counter survives a restart.

Since 2026-12-07 (STA-576) the pass also deletes the secrets that no row names, which the weekly `secret-gc` sweep did before. A commit that gives up a secret hands its ref to the workflow. A sign-in's refresh, a plugin route's move to another gateway, and a probe's revoke that its own connection could not commit call `discard_secret`, and the `after_commit` hook sends the refs in the workflow's `discard` signal, then `ask`. A probe's revoke that did commit on its own connection names its ref to `start_gateway_cleanup`. The settings and endpoint routes delete the secret themselves after their commit and hand it over only when that delete fails. `discard` only stores refs, so a run that an older worker left open still replays. Each ref is a version of kind `secret` with its own retry deadline.

A control worker outside a local environment also asks for one `vault` version when it starts (`_start_cleanup_targets`). That version lists the whole vault, and so finds a secret whose process died before its ask went out, or whose row never committed. A listing or a delete that fails refuses the `vault` version, which lists again at its deadline. A local worker never asks for it, since its database may not name what a shared vault holds.

Both kinds go through one check (`orphaned_secrets`), in one transaction: it reads the refs a launch writes before its row commits (each plugin route's key on the current gateway, and each unfinished job's own-key judge key), takes the registry lock, and reads the seven columns that own a secret. The transaction ends before the first delete, so the deletes never block a launch. The check keeps a ref that any of these, or a setting, names. A ref it finds unnamed cannot be named later. A random ref is known only to its writer, which holds the registry lock from before it writes the secret until it commits. A gateway key's ref is in a committed row before its key is written, or among the refs read first.

`AnalyzeBoardFollowWorkflow` (id `analyze-follow-{kind}-{owner}`) was removed on 2026-11-12: the rebuild pass recalculates what a scored trial touched itself, under a `score` mark. No worker registers the type or its `analyze_follow_pass` activity and nothing starts a new one. An execution open across that release cannot progress, and a cancel would never be taken, since no worker can run it. Worker startup ends it: `ensure_reconcile` terminates every running execution on its control queue whose type is listed in `_RETIRED_WORKFLOWS` (`ge_worker/schedules.py`), beside the retired Schedules it deletes, and another deployment's queue is left alone. The next workflow type to be removed is a row in that tuple. Nothing is lost with a follow: a board's pending rebuild is its mark row, which the rebuild pass reads. `okf/architectures/analyze-board.md` has the rules.

## Round registry

`RoundRegistryWorkflow` (id `round-registry.<deployment>`, control queue, started with `USE_EXISTING` and an `ask` signal) gives each complete community round of a marked dataset a stored id (run-outcome-classification.md). It replaced the five-minute `round-registry` reconcile row on 2026-11-27. Each pass waits `REGISTRY_GAP` (5 minutes, the row's old cadence, so no deployment runs more passes than before and an idle one runs none), then runs the `housekeeping` activity with `register_completed_rounds`, so the pass logs the same line and fields as the row did. The workflow runs one more pass, after another full gap, when an ask arrived during a pass. The pass reads the marks as it starts, so a mark committed before that read is registered by that pass, and one committed after it waits for that pass to end and then the full gap. The workflow ends when no ask arrived, and continues as new on the server's suggestion, since each ask adds history. A pass gets one attempt (`ONE_ATTEMPT`), and a cancel during a pass ends the run instead of counting as a failed pass. After a failure the workflow waits `wait_after_failure` (30 s, doubling with each failure in a row, kept across continue-as-new, and ended early by an ask), then the full gap, and runs the pass again until one lands. A dataset that keeps failing keeps its marks and is read less often than the row read it. A commit that writes a mark asks once its outermost transaction commits: `mark_round_registry` (each family the score drain or a commit projects) and `mark_every_round_registry` (the score worker's start-up pass) call `request_round_registry` when they inserted a mark, the `after_commit` hook in `db/session.py` starts the workflow (`start_round_registry`), and a rollback drops the asks of the transaction or savepoint that rolled back, along with those of any savepoint released into it. The API, every job worker scope, the score worker and the dataset worker set the starter; the CLI records the ask and runs one pass in its own process when the command ends. A failed start is logged and retried on a doubling wait. The marks are the outbox: an ask lost with its process leaves its marks, which the next mark's pass reads. The API, every job worker and the dataset worker also ask once at start when a mark waits (`ask_marked_beside`, one existence read of `round_registry_marks`, run again on a doubling wait when the read fails), and the score worker's start-up pass marks every dataset and asks.
