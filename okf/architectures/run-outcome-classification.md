---
type: architecture
title: "Run Outcome Classification"
description: "How a trial's outcome is decided at ingest (scored, no_answer, failed attempt, void) and how a run group partitions it along the task and trial axes without double counting."
resource: "packages/ge-core/src/ge_core/harbor/attempt_outcome.py"
tags:
  - architecture
  - run-groups
  - ingest
  - outcome-truth
  - failure-fidelity
timestamp: "2026-10-03T03:34:58Z"
status: stable
sources:
  - resource: "services/api/src/ge_api/services/cli_evidence_storage.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "services/api/src/ge_api/services/cli_evidence_policy.py"
  - ".notes/tickets/functional/done/166-run-group-outcome-truth-and-drilldown.md"
  - ".notes/tickets/functional/done/182-infrastructure-failure-retry-policy.md"
  - resource: "services/api/src/ge_api/services/results.py"
  - resource: "packages/ge-core/src/ge_core/harbor/verifier_details.py"
  - resource: "services/api/src/ge_api/services/evaluation_config.py"
  - resource: "services/api/src/ge_api/services/evaluation_config_backfill.py"
  - resource: "services/api/src/ge_api/services/run_groups.py"
  - resource: "services/api/src/ge_api/services/attempt_outcome_backfill.py"
  - resource: "services/worker/src/ge_worker/service.py"
verified:
  by: "claude-opus-5-5"
  at: "2026-10-03T03:34:58Z"
  method: "#654 third review (2026-10-03): the outcome command builds its resolver only with --include-score-reasons; read against cli._run_attempt_outcome_backfill."
  details: "Earlier: #654 second review (2026-10-03): the resolver paragraph now says it is built from settings alone, opens a session per resolve, and that protected projections get no score reason either; read against cli._admin_trial_resolver and attempt_outcome_backfill._retained_no_answer. Earlier: #654 review fixes (2026-10-03): added the shared admin resolver (cli._admin_trial_resolver, both backfill commands open stored trees) and the protected-projection exclusion (cli_evidence_policy.protected_projection) to the verifier-details paragraph; read against cli.py, attempt_outcome_backfill.py and verifier_details_backfill.py. Earlier: Stored host-attested trees (2026-10-03, principal's call): the verifier-details paragraph now says a stored host_attested tree is trusted by the digest ingest recorded, as a batch one is, and both backfills read it; read against retained_evidence_validator and _retained_no_answer in attempt_outcome_backfill.py, the unattestable report field and CLI count removed. Earlier: U11 (2026-10-02): searched this note for the worker key, worker credential, vault, phase_storage and lane_output_storage_for and read each hit against factory.gcp_worker_credentials, gcp_batch/credentials.worker_credentials, the five clients and job_logs/content_store_sweep signatures; rewrote the passages that named the vault key; test_factory_bundle_close_invokes_all_six_gcp_clients (impersonated, no vault read) and test_gcp_log_client_uses_the_impersonated_worker red then green. Earlier: Store nothing, layer 5 (SN-U11, 2026-10-02): the verifier-details section says companions are read from the job's stored task manifest (_task_trees, TASK_COMPANION_FILES, MAX_COMPANION_BYTES), no implicit bundle_root, and remote agent-failed jobs are classified by the Batch rules. Read against results.py, verifier_details.py and attempt_outcome.py; test_reward_details.py green. Earlier: Store nothing, layer 5 (SN-U11, 2026-10-02): the verifier-details section says companions are read from the job's stored task manifest (_task_trees, TASK_COMPANION_FILES, MAX_COMPANION_BYTES), no implicit bundle_root, and remote agent-failed jobs are classified by the Batch rules. Read against results.py, verifier_details.py and attempt_outcome.py; test_reward_details.py green. Earlier: Store nothing, layer 4 (SN-U9, 2026-10-02): the CLI snapshot paragraph says imports record output_dir as cas:<digest> and older absolute paths decode through task_reference_digest. Read against bundle.task_reference_digest and run_outputs.job_output_reference. Earlier: Store nothing, layer 3 (SN-U7, 2026-10-02): the CLI snapshot paragraph says job_output_reference returns the stored snapshot and readers stream it from its manifest with no trial-artifacts cache; the backfill paragraph says the verifying reader checks the stored tree and host_attested stored trees are skipped. Read against run_outputs.py, trial_artifacts.py, attempt_outcome_backfill.py and verifier_details.py. Earlier: Continuation runs (2026-10-02): read against evaluation_config.py, runs.py, runs-client.ts and completed-runs-table.tsx. Continuation runs (2026-10-02): new section on the continue_until_budget evaluation label, the RunRead continuation record and the runs-table label; read against evaluation_config._safe_options, runs._continuation_read and completed-runs-table.tsx; test_a_continuation_run_is_its_own_labelled_configuration and the web label test red then green. Earlier: Earlier: Concurrency cap (2026-10-01): one clause on the confirm's cap, read against benchmarks-index.tsx. Earlier: Communal rounds (2026-09-30): rewrote the community leaderboard section and the library-card paragraph (round_pool ordinals, contributors, communal progress, route categories by principal decision), read against the query. Earlier: Grader failure stage (2026-09-30, Codex on PR 590): the classification bullet adds batch_job_failed under its phase, its runs-table label, and the grader regrade; re-read against gcp_batch_runner.py, runs-table.tsx and service._record_terminal_failure; runs-surface label test red then green. Earlier: In-process Cloud SQL (2026-09-30): settings.py gained two Cloud SQL connection fields; no outcome or projection setting this note describes changed. Earlier: In-process Cloud SQL (2026-09-30): settings.py gained two Cloud SQL connection fields; no outcome or projection setting this note describes changed. Earlier: Parity switches (2026-09-30): openapi.json gain the admin-only GET /health/capabilities (CapabilityReportRead, DeploymentCapabilityRead); read this note for any health or capability-report claim and found none; nothing changed. Earlier: Harness release sync (2026-09-30): service.py gained JobService.sync_harness_releases; the harness-version projection this note describes still reads the pin through pinned_version, which the sync does not change. Earlier: Run-group cancel drains (2026-09-30): mapped through run_groups.py; read the three cancel hits (purge of failed/cancelled runs, per-trial lifecycle, panel access), none of which the cancel rule touches. Earlier: Self-hosted alias quant (2026-09-30): added the self-hosted RunRead projection (model_quantization, model_reasoning from the frozen job_gateway_routes row) and the completed-runs wording; read against runs.py _self_hosted_models_by_job/run_read, runs-client.ts runFromWire and completed-runs-table.tsx runModelLabel/runReasoningLabel; test_runs_surface and completed-runs-table tests red then green. Earlier: Roster verdict split (2026-09-30): mapped through hooks.ts and the task workbench; searched the body for roster, picker, harness, launcher and EmptyRun and read each hit (run-outcome fields: harness identity, version, funding; and the launcher-stays-mounted paragraph, which benchmark-detail.tsx still does); the change splits the picker's list into verdicts and full rows and touches no outcome, ingest or classification claim here. Earlier: Sign-in required (2026-09-30): benchmark-detail.tsx lost VisitorBenchmarkDetail; re-read the leaderboard paragraph against it, routers/datasets.py (OptionalUser unchanged) and api/ge/[...path]/route.ts; nothing else this note documents changed. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: Lazy picker reads (2026-09-29): mapped through hooks.ts and the workbenches; re-read the launcher-mount paragraph and every paragraph naming hooks.ts or the workbench against the change, which threads loadAgentModels to the run-setup selector; nothing this note documents changed. Earlier: AGY leaderboard eligibility: unit, live-ingest, and backfill regressions cover matching-provider admission, mismatched-provider refusal, and distinct role credentials; focused validation recorded in the PR. Earlier: Launcher persists: one paragraph added after the bulk-result sentence. Earlier: Leaderboard progress fix: exact regression failed before and passed after; dataset-read suite 94 passed; a read-only live APEX query changed from Sonnet 5 at 30/240 to Sonnet 5.5 at 149/240. Earlier: Zone stock-out placement (2026-09-28): re-read against services/run_groups.py and ge_worker/service.py; no failure reason is added (placement_no_capacity now follows only a full pass, capacity_unavailable becomes rarer) and the stockout read on RunGroupRead does not classify outcomes; no body change. Earlier: Exact-run stage: One paragraph added to the logs-are-job-evidence section. Earlier: judge catalog fix: attestation only, no body change. Earlier: Temporal job execution (2026-09-25): services/runs.py now derives a run's preflight_pending and publish_pending from job_submissions.wait_reason after the migration dropped sandbox_preflight_pending_at and pending_image_publish_*; re-read against runs.py and the classification rules -- the run-facing status projection is otherwise unchanged and nothing this note documents changed; API runs suite green. Earlier: credential edit: attestation only, no body change. Earlier: PR 486 Codex security review: run and leaderboard responses derive a domain-separated digest only from their public projection and collapse persisted configurations that differ only in hidden environment or judge-provider fields; the bulk graded-run route materializes completion eligibility once, admits one request per principal and four process-wide, and applies a ten-second deadline across admission, query, and hydration; 149 focused run and dataset-read tests passed. Earlier: Ticket 211 foundation and PR review: trial ingest and bounded backfill project a public-safe evaluation configuration. Direct CLI routes use the provider registry; resolved Anthropic evidence must name a stable claude-* model rather than a moving alias; missing or sentinel-unknown harness versions remain unresolved. The identity includes the runner-selected environment type and source-build posture after validating and removing runner-private paths, image maps, registry hosts, and token paths. A task-default judge with a credential includes the credential's public provider. Persisted JobGatewayRoute presence, independent of platform or BYO funding, proves the agent channel and the runner's OpenAI-compatible verifier channel; configurations cannot infer gateway routing from funding source alone. Platform and BYO gateway configurations require the complete API-key, base-URL, fixed extra-env, and nested agent-kwarg shape from the reviewed registry, while Codex and Antigravity OAuth paths are accepted only in the runner-owned UUID/secrets/file shape. Grader-only replacements retain the original agent lineage and full retries become independent agent sources, so replay and backfill use the correct agent quantization. Fresh runs remain unresolved when either a GCP per-job secret exposes a separate judge credential or a shared gateway key exposes a distinct judge model; grader-only regrades remain eligible because they run no agent phase. Re-read against evaluation_config.py, evaluation_config_backfill.py, evaluation_config_lineage.py, results.py, run_group_retries.py, local_runner.py, credential.py, and migration 211; make check passed 8318 Python tests and 1799 web tests plus the production build. Earlier: ticket 442 (2026-09-23): openapi.json gained one nullable field on UserCredentialRead; re-read -- outcome classification unaffected. Earlier: ticket 480 / PR 483 round 1 (2026-09-23): a fractional 0-1 check verdict now records its number as raw instead of a binary fail (only 1 is pass and only 0 is fail); sentence added to the check-list paragraph; ge-core verifier details suite green. Earlier: ticket 480 (2026-09-23): added the check-list details format (`CheckListFields` + one generic `_check_list` converter) with AutomationBench `assertion_results.json` as its first registry row, and the details read now accepts a top-level array; paragraph added under Criteria from any grader, written against ge_core/harbor/verifier_details.py; the ge-core verifier details suite is green, no API suite run. Earlier: ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek), the only reason this note was mapped; re-read against the run outcome classification rules -- unaffected, nothing here changed. ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's model catalog is now live-enumerated; the retained PR334 AGY_MODEL_EFFORT incident this note cites is historical and unaffected); nothing this note documents changed. ticket 455 (2026-09-21): `list_runs` and `GET /runs` gained `include_purged` and hide `purged_at` rows by default; paragraph added under Run-facing projection and re-read against services/runs.py and routers/runs.py; nothing else this note documents changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run outcome classification is not touched by it and nothing this note documents changed. Earlier: ticket 451 (2026-09-20): added the verifier-details format registry, how a grade_details.json grader's criteria reach the record and the panel, and the verifier-details backfill with its trust rule; written against ge_core/harbor/verifier_details.py, results.py, verifier_details_backfill.py and web/src/lib/verifier.ts; core, reward-details, backfill and web verifier suites green, and the backfill was run for job 55380b97 on the dev database, not a full-suite run. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, run outcome classification is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: web/tasks/[id]/workbench.tsx only changed its Run button's label and a load-notice row when an unloaded Studio target is selected; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: ticket 424 / PR 423 (rebased onto #420, 2026-09-17T12:51:45Z): per-credential priced listings ride the roster (rosterWithListings), publish as each settles, retry unless terminal, honour Retry-After, read stale once prices age out; the credential-models route queues before its first DB read; account listings never use the platform key; no outcome or classification change; web 1350, api credential-models 10, core catalogs 33 green; then as before: 414 layer 4: transcript viewer rebuilt from the approved prototype (one row per tool call with wrench, brain, person, document and speech marks; results inline; sticky turn headers with the live dot; follow-and-jump; steps merged and sorted by step_id; lane/phase/tier strip; attempt-failure and terminal-error strip; streaming job logs); browser-side codex/grok projectors deleted; the tail stamps arrival time on steps; web type-check, eslint, vitest 1636 green; ge-core tail, publisher and VM suites green; then as before: ticket 421 (rebased onto #417, 2026-09-17T01:13:00Z): the task page mounts `EmptyRun` with `onTargetChange`, `devUserId`, credentials and endpoints; no outcome or classification change, mount-site wiring only; workbench suites green; then as before: 414 layer 2 r3: project_oversized_transcript opens the harness's mapped log name (agent_log_name, cline.txt for cline-cli) instead of agent/<agent>.txt; test_a_harness_with_a_mapped_log_name_folds_from_its_own_file red then green; dataset loading and outcome classification unchanged; then as before: PR 415 r6 (head 0afe8c63, 2026-09-16T20:21:46Z): list-form RewardKit dimensions fold into one dimension with pooled criteria; a truncated recorded document renders as the retained tail in the complete-without-trajectory fallback (Codex P2 x2); lib, data and module suites 1013 green; then as before: PR 415 r5 (head 4ee31ba9, 2026-09-16T20:11:59Z): criterion id/name must be strings; the panel's provenance counts a task-specific reward-details.json as graded evidence (Codex P2 x2); lib and module suites 641 green; then as before: PR 415 r4 (head 3d7d30e8, 2026-09-16T20:04:43Z): isDimensionShaped also requires string-or-null judge.agent/judge.model (Codex P2); verifier and module suites 312 green; then as before: PR 415 r3 (head 10c80de3, 2026-09-16T19:57:44Z): the complete-without-trajectory path publishes the completed preview first and upgrades to the recorded transcript when it arrives (Codex P2); full web 1642 green; then as before: PR 415 r2 (head a36697c6, 2026-09-16T19:48:19Z): Codex round 1 fixed with a red-then-green test each: failed/cancelled frames accept a null trajectory; isDimensionShaped validates every field deriveDimension reads; authoritative_trajectory_state treats UnicodeDecodeError as refused; the complete-without-trajectory fallback skips /trials/{uuid} for a live reference. API stream suite 32, core live-trajectory 24, full web 1641 green; then as before: ticket 419 part A: a complete terminal with no trajectory publishes status complete and falls back to the recorded transcript with a neutral notice (hooks.ts, trial-stream.ts nullable trajectory); the verifier panel treats only entries with a numeric score as reward dimensions and shows 'task-specific reward details' otherwise, fixing the toFixed crash on a task's own reward-details.json (web focused suites green); outcome classification rules unchanged; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; outcome classification is untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation from merged main: PR 397 r2: outranked ranks tied submitted_at by job_id so exactly one successful replacement is authoritative; dataset-reads regression test green; then as before: web regrade control: attempt_failure on the trial retry state, judge picker posts selectors and credential; trial-review, trial-stream, launcher and workbench vitest suites green (135); then as before: judge_model_unsupported classification (provider refused the judge model; not retryable as submitted) and batch attestation carrying verifier stdout detail; core and ingest suites green; then as before: ticket 415: workbench passes the boot-disk pick through unchanged; then as before; then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: PR 387 r4: run_groups digest normalisation rule; outcome classification unchanged; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: Imported-trial artifact, analysis, and live-stream readers now retain one cache lease from admission through evidence consumption; current-main model-effort launch plumbing and projected-transcript behavior are preserved. Cross-host recovery, eviction-race, lease cleanup, exact-limit, and authorization checks pass. Trial outcome authority is unchanged. Earlier: PR 486 Codex security review: run and leaderboard responses derive a domain-separated digest only from their public projection and collapse persisted configurations that differ only in hidden environment or judge-provider fields; the bulk graded-run route materializes completion eligibility once, admits one request per principal and four process-wide, and applies a ten-second deadline across admission, query, and hydration; 149 focused run and dataset-read tests passed. Earlier: Ticket 211 foundation and PR review: trial ingest and bounded backfill project a public-safe evaluation configuration. Direct CLI routes use the provider registry; resolved Anthropic evidence must name a stable claude-* model rather than a moving alias; missing or sentinel-unknown harness versions remain unresolved. The identity includes the runner-selected environment type and source-build posture after validating and removing runner-private paths, image maps, registry hosts, and token paths. A task-default judge with a credential includes the credential's public provider. Persisted JobGatewayRoute presence, independent of platform or BYO funding, proves the agent channel and the runner's OpenAI-compatible verifier channel; configurations cannot infer gateway routing from funding source alone. Platform and BYO gateway configurations require the complete API-key, base-URL, fixed extra-env, and nested agent-kwarg shape from the reviewed registry, while Codex and Antigravity OAuth paths are accepted only in the runner-owned UUID/secrets/file shape. Grader-only replacements retain the original agent lineage and full retries become independent agent sources, so replay and backfill use the correct agent quantization. Fresh runs remain unresolved when either a GCP per-job secret exposes a separate judge credential or a shared gateway key exposes a distinct judge model; grader-only regrades remain eligible because they run no agent phase. Re-read against evaluation_config.py, evaluation_config_backfill.py, evaluation_config_lineage.py, results.py, run_group_retries.py, local_runner.py, credential.py, and migration 211; make check passed 8318 Python tests and 1799 web tests plus the production build. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: ticket 442 (2026-09-23): openapi.json gained one nullable field on UserCredentialRead; re-read -- outcome classification unaffected. Earlier: ticket 480 / PR 483 round 1 (2026-09-23): a fractional 0-1 check verdict now records its number as raw instead of a binary fail (only 1 is pass and only 0 is fail); sentence added to the check-list paragraph; ge-core verifier details suite green. Earlier: ticket 480 (2026-09-23): added the check-list details format (`CheckListFields` + one generic `_check_list` converter) with AutomationBench `assertion_results.json` as its first registry row, and the details read now accepts a top-level array; paragraph added under Criteria from any grader, written against ge_core/harbor/verifier_details.py; the ge-core verifier details suite is green, no API suite run. Earlier: ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek), the only reason this note was mapped; re-read against the run outcome classification rules -- unaffected, nothing here changed. ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's model catalog is now live-enumerated; the retained PR334 AGY_MODEL_EFFORT incident this note cites is historical and unaffected); nothing this note documents changed. ticket 455 (2026-09-21): `list_runs` and `GET /runs` gained `include_purged` and hide `purged_at` rows by default; paragraph added under Run-facing projection and re-read against services/runs.py and routers/runs.py; nothing else this note documents changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run outcome classification is not touched by it and nothing this note documents changed. Earlier: ticket 451 (2026-09-20): added the verifier-details format registry, how a grade_details.json grader's criteria reach the record and the panel, and the verifier-details backfill with its trust rule; written against ge_core/harbor/verifier_details.py, results.py, verifier_details_backfill.py and web/src/lib/verifier.ts; core, reward-details, backfill and web verifier suites green, and the backfill was run for job 55380b97 on the dev database, not a full-suite run. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, run outcome classification is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: web/tasks/[id]/workbench.tsx only changed its Run button's label and a load-notice row when an unloaded Studio target is selected; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: ticket 424 / PR 423 (rebased onto #420, 2026-09-17T12:51:45Z): per-credential priced listings ride the roster (rosterWithListings), publish as each settles, retry unless terminal, honour Retry-After, read stale once prices age out; the credential-models route queues before its first DB read; account listings never use the platform key; no outcome or classification change; web 1350, api credential-models 10, core catalogs 33 green; then as before: 414 layer 4: transcript viewer rebuilt from the approved prototype (one row per tool call with wrench, brain, person, document and speech marks; results inline; sticky turn headers with the live dot; follow-and-jump; steps merged and sorted by step_id; lane/phase/tier strip; attempt-failure and terminal-error strip; streaming job logs); browser-side codex/grok projectors deleted; the tail stamps arrival time on steps; web type-check, eslint, vitest 1636 green; ge-core tail, publisher and VM suites green; then as before: ticket 421 (rebased onto #417, 2026-09-17T01:13:00Z): the task page mounts `EmptyRun` with `onTargetChange`, `devUserId`, credentials and endpoints; no outcome or classification change, mount-site wiring only; workbench suites green; then as before: 414 layer 2 r3: project_oversized_transcript opens the harness's mapped log name (agent_log_name, cline.txt for cline-cli) instead of agent/<agent>.txt; test_a_harness_with_a_mapped_log_name_folds_from_its_own_file red then green; dataset loading and outcome classification unchanged; then as before: PR 415 r6 (head 0afe8c63, 2026-09-16T20:21:46Z): list-form RewardKit dimensions fold into one dimension with pooled criteria; a truncated recorded document renders as the retained tail in the complete-without-trajectory fallback (Codex P2 x2); lib, data and module suites 1013 green; then as before: PR 415 r5 (head 4ee31ba9, 2026-09-16T20:11:59Z): criterion id/name must be strings; the panel's provenance counts a task-specific reward-details.json as graded evidence (Codex P2 x2); lib and module suites 641 green; then as before: PR 415 r4 (head 3d7d30e8, 2026-09-16T20:04:43Z): isDimensionShaped also requires string-or-null judge.agent/judge.model (Codex P2); verifier and module suites 312 green; then as before: PR 415 r3 (head 10c80de3, 2026-09-16T19:57:44Z): the complete-without-trajectory path publishes the completed preview first and upgrades to the recorded transcript when it arrives (Codex P2); full web 1642 green; then as before: PR 415 r2 (head a36697c6, 2026-09-16T19:48:19Z): Codex round 1 fixed with a red-then-green test each: failed/cancelled frames accept a null trajectory; isDimensionShaped validates every field deriveDimension reads; authoritative_trajectory_state treats UnicodeDecodeError as refused; the complete-without-trajectory fallback skips /trials/{uuid} for a live reference. API stream suite 32, core live-trajectory 24, full web 1641 green; then as before: ticket 419 part A: a complete terminal with no trajectory publishes status complete and falls back to the recorded transcript with a neutral notice (hooks.ts, trial-stream.ts nullable trajectory); the verifier panel treats only entries with a numeric score as reward dimensions and shows 'task-specific reward details' otherwise, fixing the toFixed crash on a task's own reward-details.json (web focused suites green); outcome classification rules unchanged; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; outcome classification is untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation from merged main: PR 397 r2: outranked ranks tied submitted_at by job_id so exactly one successful replacement is authoritative; dataset-reads regression test green; then as before: web regrade control: attempt_failure on the trial retry state, judge picker posts selectors and credential; trial-review, trial-stream, launcher and workbench vitest suites green (135); then as before: judge_model_unsupported classification (provider refused the judge model; not retryable as submitted) and batch attestation carrying verifier stdout detail; core and ingest suites green; then as before: ticket 415: workbench passes the boot-disk pick through unchanged; then as before; then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: PR 387 r4: run_groups digest normalisation rule; outcome classification unchanged; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: Imported-trial artifact, analysis, and live-stream readers now retain one cache lease from admission through evidence consumption; current-main model-effort launch plumbing and projected-transcript behavior are preserved. Cross-host recovery, eviction-race, lease cleanup, exact-limit, and authorization checks pass. Trial outcome authority is unchanged. Earlier (main): harness versions PR 499 Codex (2026-09-25): the numeric projection reads a nameless config.agent as the trial's own CLI; one clause added; CLI import test red then green. Earlier: harness versions PR 499 review 08ce6138a (2026-09-25): migrations 464 and 465 validate their new checks in an autocommit block after the NOT VALID adds commit; one clause added; migration test red then green. Earlier: harness versions PR 499 review 64bb60d71 (2026-09-25): a live reference's view loads the recorded version under the ingested trial id, and a numeric-grading-v1 CLI import keeps the admitted pin; two sentences added; hooks and CLI import tests red then green. Earlier: harness versions PR 499 code review (2026-09-25): a pinned trial whose Harbor echo differs from its pin is now unverified instead of null, so null means unpinned; sentence edited; ingest test red then green. Earlier: harness versions PR 499 CodeRabbit round (2026-09-25): the streamed transcript now keeps the recorded version fields for unpinned trials too; sentence edited; hooks test red then green. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions PR 492 review (body findings, 2026-09-24): _trajectory_agent now treats an undecodable trajectory as missing, so a corrupt agent-phase file cannot abort a batch ingest; sentence extended; batch binding test red then green. Earlier: harness versions PR 492 review 4 (2026-09-24): no version verdict unless the config pin equals agent_info.version (the stored agent_version); sentence updated; test_reward_details red then green. Earlier: harness versions PR 492 review 3 (2026-09-24): ingest reads the pin only from a config.agent entry whose name is absent or the trial CLI; sentence updated; test_reward_details red then green. Earlier: harness versions PR 492 review 2 (2026-09-24): a batch two-phase trial reads its version report from the agent-phase trajectory, and the web keeps the recorded version check when terminal streamed ATIF replaces the transcript; two sentences added. test_cli_batch_call_binding and hooks tests red then green. Earlier: harness versions PR 492 review (2026-09-24): ingest parses each trajectory once for the resolved model and the version report, and accepts the report only when the trajectory agent.name is the trial CLI; sentence updated. test_reward_details red then green. Earlier: harness versions layer 3b (2026-09-24): ingest now stores trials.reported_agent_version and trials.agent_version_check (migration 465a1b2c3d4e) and TrialRead returns both; new paragraph after the pinned-release rule. Read against results.py and cli_run_import.py; test_reward_details.py and test_cli_run_import.py red then green. Earlier: harness versions layer 2 fix (2026-09-24): evaluation_config refused every pinned trial because the release kwarg (version) is not a launch option; it now lifts the kwarg out, requires admits() and equality with agent_info.version, and keeps the trial comparable. New paragraph after the evaluation configuration description; test_evaluation_config.py red then green, full API suite green. Earlier: harness versions layer 2 (2026-09-23): openapi.json gained harness_version on RunGroupTargetRead, comparison_id on RunGroupRead and the submit request, harness_versions on the launch requests and HarnessVersionsRead on the roster; re-read, outcome classification unaffected (evaluation_config.py is untouched in this layer). Earlier: ticket 442 (2026-09-23): openapi.json gained one nullable field on UserCredentialRead; re-read -- outcome classification unaffected. Earlier: ticket 480 / PR 483 round 1 (2026-09-23): a fractional 0-1 check verdict now records its number as raw instead of a binary fail (only 1 is pass and only 0 is fail); sentence added to the check-list paragraph; ge-core verifier details suite green. Earlier: ticket 480 (2026-09-23): added the check-list details format (`CheckListFields` + one generic `_check_list` converter) with AutomationBench `assertion_results.json` as its first registry row, and the details read now accepts a top-level array; paragraph added under Criteria from any grader, written against ge_core/harbor/verifier_details.py; the ge-core verifier details suite is green, no API suite run. Earlier: ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek), the only reason this note was mapped; re-read against the run outcome classification rules -- unaffected, nothing here changed. ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's model catalog is now live-enumerated; the retained PR334 AGY_MODEL_EFFORT incident this note cites is historical and unaffected); nothing this note documents changed. ticket 455 (2026-09-21): `list_runs` and `GET /runs` gained `include_purged` and hide `purged_at` rows by default; paragraph added under Run-facing projection and re-read against services/runs.py and routers/runs.py; nothing else this note documents changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run outcome classification is not touched by it and nothing this note documents changed. Earlier: ticket 451 (2026-09-20): added the verifier-details format registry, how a grade_details.json grader's criteria reach the record and the panel, and the verifier-details backfill with its trust rule; written against ge_core/harbor/verifier_details.py, results.py, verifier_details_backfill.py and web/src/lib/verifier.ts; core, reward-details, backfill and web verifier suites green, and the backfill was run for job 55380b97 on the dev database, not a full-suite run. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, run outcome classification is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: web/tasks/[id]/workbench.tsx only changed its Run button's label and a load-notice row when an unloaded Studio target is selected; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: ticket 424 / PR 423 (rebased onto #420, 2026-09-17T12:51:45Z): per-credential priced listings ride the roster (rosterWithListings), publish as each settles, retry unless terminal, honour Retry-After, read stale once prices age out; the credential-models route queues before its first DB read; account listings never use the platform key; no outcome or classification change; web 1350, api credential-models 10, core catalogs 33 green; then as before: 414 layer 4: transcript viewer rebuilt from the approved prototype (one row per tool call with wrench, brain, person, document and speech marks; results inline; sticky turn headers with the live dot; follow-and-jump; steps merged and sorted by step_id; lane/phase/tier strip; attempt-failure and terminal-error strip; streaming job logs); browser-side codex/grok projectors deleted; the tail stamps arrival time on steps; web type-check, eslint, vitest 1636 green; ge-core tail, publisher and VM suites green; then as before: ticket 421 (rebased onto #417, 2026-09-17T01:13:00Z): the task page mounts `EmptyRun` with `onTargetChange`, `devUserId`, credentials and endpoints; no outcome or classification change, mount-site wiring only; workbench suites green; then as before: 414 layer 2 r3: project_oversized_transcript opens the harness's mapped log name (agent_log_name, cline.txt for cline-cli) instead of agent/<agent>.txt; test_a_harness_with_a_mapped_log_name_folds_from_its_own_file red then green; dataset loading and outcome classification unchanged; then as before: PR 415 r6 (head 0afe8c63, 2026-09-16T20:21:46Z): list-form RewardKit dimensions fold into one dimension with pooled criteria; a truncated recorded document renders as the retained tail in the complete-without-trajectory fallback (Codex P2 x2); lib, data and module suites 1013 green; then as before: PR 415 r5 (head 4ee31ba9, 2026-09-16T20:11:59Z): criterion id/name must be strings; the panel's provenance counts a task-specific reward-details.json as graded evidence (Codex P2 x2); lib and module suites 641 green; then as before: PR 415 r4 (head 3d7d30e8, 2026-09-16T20:04:43Z): isDimensionShaped also requires string-or-null judge.agent/judge.model (Codex P2); verifier and module suites 312 green; then as before: PR 415 r3 (head 10c80de3, 2026-09-16T19:57:44Z): the complete-without-trajectory path publishes the completed preview first and upgrades to the recorded transcript when it arrives (Codex P2); full web 1642 green; then as before: PR 415 r2 (head a36697c6, 2026-09-16T19:48:19Z): Codex round 1 fixed with a red-then-green test each: failed/cancelled frames accept a null trajectory; isDimensionShaped validates every field deriveDimension reads; authoritative_trajectory_state treats UnicodeDecodeError as refused; the complete-without-trajectory fallback skips /trials/{uuid} for a live reference. API stream suite 32, core live-trajectory 24, full web 1641 green; then as before: ticket 419 part A: a complete terminal with no trajectory publishes status complete and falls back to the recorded transcript with a neutral notice (hooks.ts, trial-stream.ts nullable trajectory); the verifier panel treats only entries with a numeric score as reward dimensions and shows 'task-specific reward details' otherwise, fixing the toFixed crash on a task's own reward-details.json (web focused suites green); outcome classification rules unchanged; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; outcome classification is untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation from merged main: PR 397 r2: outranked ranks tied submitted_at by job_id so exactly one successful replacement is authoritative; dataset-reads regression test green; then as before: web regrade control: attempt_failure on the trial retry state, judge picker posts selectors and credential; trial-review, trial-stream, launcher and workbench vitest suites green (135); then as before: judge_model_unsupported classification (provider refused the judge model; not retryable as submitted) and batch attestation carrying verifier stdout detail; core and ingest suites green; then as before: ticket 415: workbench passes the boot-disk pick through unchanged; then as before; then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: PR 387 r4: run_groups digest normalisation rule; outcome classification unchanged; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: Imported-trial artifact, analysis, and live-stream readers now retain one cache lease from admission through evidence consumption; current-main model-effort launch plumbing and projected-transcript behavior are preserved. Cross-host recovery, eviction-race, lease cleanup, exact-limit, and authorization checks pass. Trial outcome authority is unchanged. Earlier (main): Invite friends (2026-09-25): merged with main after PR 503; re-read against runs.py and dataset_reads, whose visitor filter survives the merge unchanged. Earlier: Temporal job execution (2026-09-25): services/runs.py now derives a run's preflight_pending and publish_pending from job_submissions.wait_reason after the migration dropped sandbox_preflight_pending_at and pending_image_publish_*; re-read against runs.py and the classification rules -- the run-facing status projection is otherwise unchanged and nothing this note documents changed; API runs suite green. Earlier: credential edit: attestation only, no body change. Earlier: PR 486 Codex security review: run and leaderboard responses derive a domain-separated digest only from their public projection and collapse persisted configurations that differ only in hidden environment or judge-provider fields; the bulk graded-run route materializes completion eligibility once, admits one request per principal and four process-wide, and applies a ten-second deadline across admission, query, and hydration; 149 focused run and dataset-read tests passed. Earlier: Ticket 211 foundation and PR review: trial ingest and bounded backfill project a public-safe evaluation configuration. Direct CLI routes use the provider registry; resolved Anthropic evidence must name a stable claude-* model rather than a moving alias; missing or sentinel-unknown harness versions remain unresolved. The identity includes the runner-selected environment type and source-build posture after validating and removing runner-private paths, image maps, registry hosts, and token paths. A task-default judge with a credential includes the credential's public provider. Persisted JobGatewayRoute presence, independent of platform or BYO funding, proves the agent channel and the runner's OpenAI-compatible verifier channel; configurations cannot infer gateway routing from funding source alone. Platform and BYO gateway configurations require the complete API-key, base-URL, fixed extra-env, and nested agent-kwarg shape from the reviewed registry, while Codex and Antigravity OAuth paths are accepted only in the runner-owned UUID/secrets/file shape. Grader-only replacements retain the original agent lineage and full retries become independent agent sources, so replay and backfill use the correct agent quantization. Fresh runs remain unresolved when either a GCP per-job secret exposes a separate judge credential or a shared gateway key exposes a distinct judge model; grader-only regrades remain eligible because they run no agent phase. Re-read against evaluation_config.py, evaluation_config_backfill.py, evaluation_config_lineage.py, results.py, run_group_retries.py, local_runner.py, credential.py, and migration 211; make check passed 8318 Python tests and 1799 web tests plus the production build. Earlier: ticket 442 (2026-09-23): openapi.json gained one nullable field on UserCredentialRead; re-read -- outcome classification unaffected. Earlier: ticket 480 / PR 483 round 1 (2026-09-23): a fractional 0-1 check verdict now records its number as raw instead of a binary fail (only 1 is pass and only 0 is fail); sentence added to the check-list paragraph; ge-core verifier details suite green. Earlier: ticket 480 (2026-09-23): added the check-list details format (`CheckListFields` + one generic `_check_list` converter) with AutomationBench `assertion_results.json` as its first registry row, and the details read now accepts a top-level array; paragraph added under Criteria from any grader, written against ge_core/harbor/verifier_details.py; the ge-core verifier details suite is green, no API suite run. Earlier: ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek), the only reason this note was mapped; re-read against the run outcome classification rules -- unaffected, nothing here changed. ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's model catalog is now live-enumerated; the retained PR334 AGY_MODEL_EFFORT incident this note cites is historical and unaffected); nothing this note documents changed. ticket 455 (2026-09-21): `list_runs` and `GET /runs` gained `include_purged` and hide `purged_at` rows by default; paragraph added under Run-facing projection and re-read against services/runs.py and routers/runs.py; nothing else this note documents changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run outcome classification is not touched by it and nothing this note documents changed. Earlier: ticket 451 (2026-09-20): added the verifier-details format registry, how a grade_details.json grader's criteria reach the record and the panel, and the verifier-details backfill with its trust rule; written against ge_core/harbor/verifier_details.py, results.py, verifier_details_backfill.py and web/src/lib/verifier.ts; core, reward-details, backfill and web verifier suites green, and the backfill was run for job 55380b97 on the dev database, not a full-suite run. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, run outcome classification is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: web/tasks/[id]/workbench.tsx only changed its Run button's label and a load-notice row when an unloaded Studio target is selected; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: ticket 424 / PR 423 (rebased onto #420, 2026-09-17T12:51:45Z): per-credential priced listings ride the roster (rosterWithListings), publish as each settles, retry unless terminal, honour Retry-After, read stale once prices age out; the credential-models route queues before its first DB read; account listings never use the platform key; no outcome or classification change; web 1350, api credential-models 10, core catalogs 33 green; then as before: 414 layer 4: transcript viewer rebuilt from the approved prototype (one row per tool call with wrench, brain, person, document and speech marks; results inline; sticky turn headers with the live dot; follow-and-jump; steps merged and sorted by step_id; lane/phase/tier strip; attempt-failure and terminal-error strip; streaming job logs); browser-side codex/grok projectors deleted; the tail stamps arrival time on steps; web type-check, eslint, vitest 1636 green; ge-core tail, publisher and VM suites green; then as before: ticket 421 (rebased onto #417, 2026-09-17T01:13:00Z): the task page mounts `EmptyRun` with `onTargetChange`, `devUserId`, credentials and endpoints; no outcome or classification change, mount-site wiring only; workbench suites green; then as before: 414 layer 2 r3: project_oversized_transcript opens the harness's mapped log name (agent_log_name, cline.txt for cline-cli) instead of agent/<agent>.txt; test_a_harness_with_a_mapped_log_name_folds_from_its_own_file red then green; dataset loading and outcome classification unchanged; then as before: PR 415 r6 (head 0afe8c63, 2026-09-16T20:21:46Z): list-form RewardKit dimensions fold into one dimension with pooled criteria; a truncated recorded document renders as the retained tail in the complete-without-trajectory fallback (Codex P2 x2); lib, data and module suites 1013 green; then as before: PR 415 r5 (head 4ee31ba9, 2026-09-16T20:11:59Z): criterion id/name must be strings; the panel's provenance counts a task-specific reward-details.json as graded evidence (Codex P2 x2); lib and module suites 641 green; then as before: PR 415 r4 (head 3d7d30e8, 2026-09-16T20:04:43Z): isDimensionShaped also requires string-or-null judge.agent/judge.model (Codex P2); verifier and module suites 312 green; then as before: PR 415 r3 (head 10c80de3, 2026-09-16T19:57:44Z): the complete-without-trajectory path publishes the completed preview first and upgrades to the recorded transcript when it arrives (Codex P2); full web 1642 green; then as before: PR 415 r2 (head a36697c6, 2026-09-16T19:48:19Z): Codex round 1 fixed with a red-then-green test each: failed/cancelled frames accept a null trajectory; isDimensionShaped validates every field deriveDimension reads; authoritative_trajectory_state treats UnicodeDecodeError as refused; the complete-without-trajectory fallback skips /trials/{uuid} for a live reference. API stream suite 32, core live-trajectory 24, full web 1641 green; then as before: ticket 419 part A: a complete terminal with no trajectory publishes status complete and falls back to the recorded transcript with a neutral notice (hooks.ts, trial-stream.ts nullable trajectory); the verifier panel treats only entries with a numeric score as reward dimensions and shows 'task-specific reward details' otherwise, fixing the toFixed crash on a task's own reward-details.json (web focused suites green); outcome classification rules unchanged; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; outcome classification is untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation from merged main: PR 397 r2: outranked ranks tied submitted_at by job_id so exactly one successful replacement is authoritative; dataset-reads regression test green; then as before: web regrade control: attempt_failure on the trial retry state, judge picker posts selectors and credential; trial-review, trial-stream, launcher and workbench vitest suites green (135); then as before: judge_model_unsupported classification (provider refused the judge model; not retryable as submitted) and batch attestation carrying verifier stdout detail; core and ingest suites green; then as before: ticket 415: workbench passes the boot-disk pick through unchanged; then as before; then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: PR 387 r4: run_groups digest normalisation rule; outcome classification unchanged; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: Imported-trial artifact, analysis, and live-stream readers now retain one cache lease from admission through evidence consumption; current-main model-effort launch plumbing and projected-transcript behavior are preserved. Cross-host recovery, eviction-race, lease cleanup, exact-limit, and authorization checks pass. Trial outcome authority is unchanged. Earlier: PR 486 Codex security review: run and leaderboard responses derive a domain-separated digest only from their public projection and collapse persisted configurations that differ only in hidden environment or judge-provider fields; the bulk graded-run route materializes completion eligibility once, admits one request per principal and four process-wide, and applies a ten-second deadline across admission, query, and hydration; 149 focused run and dataset-read tests passed. Earlier: Ticket 211 foundation and PR review: trial ingest and bounded backfill project a public-safe evaluation configuration. Direct CLI routes use the provider registry; resolved Anthropic evidence must name a stable claude-* model rather than a moving alias; missing or sentinel-unknown harness versions remain unresolved. The identity includes the runner-selected environment type and source-build posture after validating and removing runner-private paths, image maps, registry hosts, and token paths. A task-default judge with a credential includes the credential's public provider. Persisted JobGatewayRoute presence, independent of platform or BYO funding, proves the agent channel and the runner's OpenAI-compatible verifier channel; configurations cannot infer gateway routing from funding source alone. Platform and BYO gateway configurations require the complete API-key, base-URL, fixed extra-env, and nested agent-kwarg shape from the reviewed registry, while Codex and Antigravity OAuth paths are accepted only in the runner-owned UUID/secrets/file shape. Grader-only replacements retain the original agent lineage and full retries become independent agent sources, so replay and backfill use the correct agent quantization. Fresh runs remain unresolved when either a GCP per-job secret exposes a separate judge credential or a shared gateway key exposes a distinct judge model; grader-only regrades remain eligible because they run no agent phase. Re-read against evaluation_config.py, evaluation_config_backfill.py, evaluation_config_lineage.py, results.py, run_group_retries.py, local_runner.py, credential.py, and migration 211; make check passed 8318 Python tests and 1799 web tests plus the production build. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: ticket 442 (2026-09-23): openapi.json gained one nullable field on UserCredentialRead; re-read -- outcome classification unaffected. Earlier: ticket 480 / PR 483 round 1 (2026-09-23): a fractional 0-1 check verdict now records its number as raw instead of a binary fail (only 1 is pass and only 0 is fail); sentence added to the check-list paragraph; ge-core verifier details suite green. Earlier: ticket 480 (2026-09-23): added the check-list details format (`CheckListFields` + one generic `_check_list` converter) with AutomationBench `assertion_results.json` as its first registry row, and the details read now accepts a top-level array; paragraph added under Criteria from any grader, written against ge_core/harbor/verifier_details.py; the ge-core verifier details suite is green, no API suite run. Earlier: ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek), the only reason this note was mapped; re-read against the run outcome classification rules -- unaffected, nothing here changed. ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's model catalog is now live-enumerated; the retained PR334 AGY_MODEL_EFFORT incident this note cites is historical and unaffected); nothing this note documents changed. ticket 455 (2026-09-21): `list_runs` and `GET /runs` gained `include_purged` and hide `purged_at` rows by default; paragraph added under Run-facing projection and re-read against services/runs.py and routers/runs.py; nothing else this note documents changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run outcome classification is not touched by it and nothing this note documents changed. Earlier: ticket 451 (2026-09-20): added the verifier-details format registry, how a grade_details.json grader's criteria reach the record and the panel, and the verifier-details backfill with its trust rule; written against ge_core/harbor/verifier_details.py, results.py, verifier_details_backfill.py and web/src/lib/verifier.ts; core, reward-details, backfill and web verifier suites green, and the backfill was run for job 55380b97 on the dev database, not a full-suite run. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, run outcome classification is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: web/tasks/[id]/workbench.tsx only changed its Run button's label and a load-notice row when an unloaded Studio target is selected; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: ticket 424 / PR 423 (rebased onto #420, 2026-09-17T12:51:45Z): per-credential priced listings ride the roster (rosterWithListings), publish as each settles, retry unless terminal, honour Retry-After, read stale once prices age out; the credential-models route queues before its first DB read; account listings never use the platform key; no outcome or classification change; web 1350, api credential-models 10, core catalogs 33 green; then as before: 414 layer 4: transcript viewer rebuilt from the approved prototype (one row per tool call with wrench, brain, person, document and speech marks; results inline; sticky turn headers with the live dot; follow-and-jump; steps merged and sorted by step_id; lane/phase/tier strip; attempt-failure and terminal-error strip; streaming job logs); browser-side codex/grok projectors deleted; the tail stamps arrival time on steps; web type-check, eslint, vitest 1636 green; ge-core tail, publisher and VM suites green; then as before: ticket 421 (rebased onto #417, 2026-09-17T01:13:00Z): the task page mounts `EmptyRun` with `onTargetChange`, `devUserId`, credentials and endpoints; no outcome or classification change, mount-site wiring only; workbench suites green; then as before: 414 layer 2 r3: project_oversized_transcript opens the harness's mapped log name (agent_log_name, cline.txt for cline-cli) instead of agent/<agent>.txt; test_a_harness_with_a_mapped_log_name_folds_from_its_own_file red then green; dataset loading and outcome classification unchanged; then as before: PR 415 r6 (head 0afe8c63, 2026-09-16T20:21:46Z): list-form RewardKit dimensions fold into one dimension with pooled criteria; a truncated recorded document renders as the retained tail in the complete-without-trajectory fallback (Codex P2 x2); lib, data and module suites 1013 green; then as before: PR 415 r5 (head 4ee31ba9, 2026-09-16T20:11:59Z): criterion id/name must be strings; the panel's provenance counts a task-specific reward-details.json as graded evidence (Codex P2 x2); lib and module suites 641 green; then as before: PR 415 r4 (head 3d7d30e8, 2026-09-16T20:04:43Z): isDimensionShaped also requires string-or-null judge.agent/judge.model (Codex P2); verifier and module suites 312 green; then as before: PR 415 r3 (head 10c80de3, 2026-09-16T19:57:44Z): the complete-without-trajectory path publishes the completed preview first and upgrades to the recorded transcript when it arrives (Codex P2); full web 1642 green; then as before: PR 415 r2 (head a36697c6, 2026-09-16T19:48:19Z): Codex round 1 fixed with a red-then-green test each: failed/cancelled frames accept a null trajectory; isDimensionShaped validates every field deriveDimension reads; authoritative_trajectory_state treats UnicodeDecodeError as refused; the complete-without-trajectory fallback skips /trials/{uuid} for a live reference. API stream suite 32, core live-trajectory 24, full web 1641 green; then as before: ticket 419 part A: a complete terminal with no trajectory publishes status complete and falls back to the recorded transcript with a neutral notice (hooks.ts, trial-stream.ts nullable trajectory); the verifier panel treats only entries with a numeric score as reward dimensions and shows 'task-specific reward details' otherwise, fixing the toFixed crash on a task's own reward-details.json (web focused suites green); outcome classification rules unchanged; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; outcome classification is untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation from merged main: PR 397 r2: outranked ranks tied submitted_at by job_id so exactly one successful replacement is authoritative; dataset-reads regression test green; then as before: web regrade control: attempt_failure on the trial retry state, judge picker posts selectors and credential; trial-review, trial-stream, launcher and workbench vitest suites green (135); then as before: judge_model_unsupported classification (provider refused the judge model; not retryable as submitted) and batch attestation carrying verifier stdout detail; core and ingest suites green; then as before: ticket 415: workbench passes the boot-disk pick through unchanged; then as before; then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: PR 387 r4: run_groups digest normalisation rule; outcome classification unchanged; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: Imported-trial artifact, analysis, and live-stream readers now retain one cache lease from admission through evidence consumption; current-main model-effort launch plumbing and projected-transcript behavior are preserved. Cross-host recovery, eviction-race, lease cleanup, exact-limit, and authorization checks pass. Trial outcome authority is unchanged. Earlier (main): harness versions PR 499 Codex (2026-09-25): the numeric projection reads a nameless config.agent as the trial's own CLI; one clause added; CLI import test red then green. Earlier: harness versions PR 499 review 08ce6138a (2026-09-25): migrations 464 and 465 validate their new checks in an autocommit block after the NOT VALID adds commit; one clause added; migration test red then green. Earlier: harness versions PR 499 review 64bb60d71 (2026-09-25): a live reference's view loads the recorded version under the ingested trial id, and a numeric-grading-v1 CLI import keeps the admitted pin; two sentences added; hooks and CLI import tests red then green. Earlier: harness versions PR 499 code review (2026-09-25): a pinned trial whose Harbor echo differs from its pin is now unverified instead of null, so null means unpinned; sentence edited; ingest test red then green. Earlier: harness versions PR 499 CodeRabbit round (2026-09-25): the streamed transcript now keeps the recorded version fields for unpinned trials too; sentence edited; hooks test red then green. Earlier: Runner code per job (2026-09-23): reviewed against this note after a change to a file this concept is also mapped to (the runner image now carries only the toolchain; the 233c-2 rebuild queue, its settings, schema fields and job column are removed); nothing this note documents changed. Earlier: harness versions PR 492 review (body findings, 2026-09-24): _trajectory_agent now treats an undecodable trajectory as missing, so a corrupt agent-phase file cannot abort a batch ingest; sentence extended; batch binding test red then green. Earlier: harness versions PR 492 review 4 (2026-09-24): no version verdict unless the config pin equals agent_info.version (the stored agent_version); sentence updated; test_reward_details red then green. Earlier: harness versions PR 492 review 3 (2026-09-24): ingest reads the pin only from a config.agent entry whose name is absent or the trial CLI; sentence updated; test_reward_details red then green. Earlier: harness versions PR 492 review 2 (2026-09-24): a batch two-phase trial reads its version report from the agent-phase trajectory, and the web keeps the recorded version check when terminal streamed ATIF replaces the transcript; two sentences added. test_cli_batch_call_binding and hooks tests red then green. Earlier: harness versions PR 492 review (2026-09-24): ingest parses each trajectory once for the resolved model and the version report, and accepts the report only when the trajectory agent.name is the trial CLI; sentence updated. test_reward_details red then green. Earlier: harness versions layer 3b (2026-09-24): ingest now stores trials.reported_agent_version and trials.agent_version_check (migration 465a1b2c3d4e) and TrialRead returns both; new paragraph after the pinned-release rule. Read against results.py and cli_run_import.py; test_reward_details.py and test_cli_run_import.py red then green. Earlier: harness versions layer 2 fix (2026-09-24): evaluation_config refused every pinned trial because the release kwarg (version) is not a launch option; it now lifts the kwarg out, requires admits() and equality with agent_info.version, and keeps the trial comparable. New paragraph after the evaluation configuration description; test_evaluation_config.py red then green, full API suite green. Earlier: harness versions layer 2 (2026-09-23): openapi.json gained harness_version on RunGroupTargetRead, comparison_id on RunGroupRead and the submit request, harness_versions on the launch requests and HarnessVersionsRead on the roster; re-read, outcome classification unaffected (evaluation_config.py is untouched in this layer). Earlier: ticket 442 (2026-09-23): openapi.json gained one nullable field on UserCredentialRead; re-read -- outcome classification unaffected. Earlier: ticket 480 / PR 483 round 1 (2026-09-23): a fractional 0-1 check verdict now records its number as raw instead of a binary fail (only 1 is pass and only 0 is fail); sentence added to the check-list paragraph; ge-core verifier details suite green. Earlier: ticket 480 (2026-09-23): added the check-list details format (`CheckListFields` + one generic `_check_list` converter) with AutomationBench `assertion_results.json` as its first registry row, and the details read now accepts a top-level array; paragraph added under Criteria from any grader, written against ge_core/harbor/verifier_details.py; the ge-core verifier details suite is green, no API suite run. Earlier: ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek), the only reason this note was mapped; re-read against the run outcome classification rules -- unaffected, nothing here changed. ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (agy's model catalog is now live-enumerated; the retained PR334 AGY_MODEL_EFFORT incident this note cites is historical and unaffected); nothing this note documents changed. ticket 455 (2026-09-21): `list_runs` and `GET /runs` gained `include_purged` and hide `purged_at` rows by default; paragraph added under Run-facing projection and re-read against services/runs.py and routers/runs.py; nothing else this note documents changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run outcome classification is not touched by it and nothing this note documents changed. Earlier: ticket 451 (2026-09-20): added the verifier-details format registry, how a grade_details.json grader's criteria reach the record and the panel, and the verifier-details backfill with its trust rule; written against ge_core/harbor/verifier_details.py, results.py, verifier_details_backfill.py and web/src/lib/verifier.ts; core, reward-details, backfill and web verifier suites green, and the backfill was run for job 55380b97 on the dev database, not a full-suite run. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, run outcome classification is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: web/tasks/[id]/workbench.tsx only changed its Run button's label and a load-notice row when an unloaded Studio target is selected; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: ticket 424 / PR 423 (rebased onto #420, 2026-09-17T12:51:45Z): per-credential priced listings ride the roster (rosterWithListings), publish as each settles, retry unless terminal, honour Retry-After, read stale once prices age out; the credential-models route queues before its first DB read; account listings never use the platform key; no outcome or classification change; web 1350, api credential-models 10, core catalogs 33 green; then as before: 414 layer 4: transcript viewer rebuilt from the approved prototype (one row per tool call with wrench, brain, person, document and speech marks; results inline; sticky turn headers with the live dot; follow-and-jump; steps merged and sorted by step_id; lane/phase/tier strip; attempt-failure and terminal-error strip; streaming job logs); browser-side codex/grok projectors deleted; the tail stamps arrival time on steps; web type-check, eslint, vitest 1636 green; ge-core tail, publisher and VM suites green; then as before: ticket 421 (rebased onto #417, 2026-09-17T01:13:00Z): the task page mounts `EmptyRun` with `onTargetChange`, `devUserId`, credentials and endpoints; no outcome or classification change, mount-site wiring only; workbench suites green; then as before: 414 layer 2 r3: project_oversized_transcript opens the harness's mapped log name (agent_log_name, cline.txt for cline-cli) instead of agent/<agent>.txt; test_a_harness_with_a_mapped_log_name_folds_from_its_own_file red then green; dataset loading and outcome classification unchanged; then as before: PR 415 r6 (head 0afe8c63, 2026-09-16T20:21:46Z): list-form RewardKit dimensions fold into one dimension with pooled criteria; a truncated recorded document renders as the retained tail in the complete-without-trajectory fallback (Codex P2 x2); lib, data and module suites 1013 green; then as before: PR 415 r5 (head 4ee31ba9, 2026-09-16T20:11:59Z): criterion id/name must be strings; the panel's provenance counts a task-specific reward-details.json as graded evidence (Codex P2 x2); lib and module suites 641 green; then as before: PR 415 r4 (head 3d7d30e8, 2026-09-16T20:04:43Z): isDimensionShaped also requires string-or-null judge.agent/judge.model (Codex P2); verifier and module suites 312 green; then as before: PR 415 r3 (head 10c80de3, 2026-09-16T19:57:44Z): the complete-without-trajectory path publishes the completed preview first and upgrades to the recorded transcript when it arrives (Codex P2); full web 1642 green; then as before: PR 415 r2 (head a36697c6, 2026-09-16T19:48:19Z): Codex round 1 fixed with a red-then-green test each: failed/cancelled frames accept a null trajectory; isDimensionShaped validates every field deriveDimension reads; authoritative_trajectory_state treats UnicodeDecodeError as refused; the complete-without-trajectory fallback skips /trials/{uuid} for a live reference. API stream suite 32, core live-trajectory 24, full web 1641 green; then as before: ticket 419 part A: a complete terminal with no trajectory publishes status complete and falls back to the recorded transcript with a neutral notice (hooks.ts, trial-stream.ts nullable trajectory); the verifier panel treats only entries with a numeric score as reward dimensions and shows 'task-specific reward details' otherwise, fixing the toFixed crash on a task's own reward-details.json (web focused suites green); outcome classification rules unchanged; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; outcome classification is untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: Existing-storage compatibility: 214 focused API tests passed. Full evidence is the import default, including existing-publication evidence. Authorized legacy artifact reads use retained originals from existing storage; numeric projection is an explicit legacy opt-in. No cloud deployment, infrastructure apply or database migration performed. Prior attestation from merged main: PR 397 r2: outranked ranks tied submitted_at by job_id so exactly one successful replacement is authoritative; dataset-reads regression test green; then as before: web regrade control: attempt_failure on the trial retry state, judge picker posts selectors and credential; trial-review, trial-stream, launcher and workbench vitest suites green (135); then as before: judge_model_unsupported classification (provider refused the judge model; not retryable as submitted) and batch attestation carrying verifier stdout detail; core and ingest suites green; then as before: ticket 415: workbench passes the boot-disk pick through unchanged; then as before; then as before: launch-options layer 3 restacked on PR 387 r4 (stack rebased onto main); then as before: PR 387 r4: run_groups digest normalisation rule; outcome classification unchanged; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: launch-options layer 2 rebased onto main after PR 385 squashed; then as before: Imported-trial artifact, analysis, and live-stream readers now retain one cache lease from admission through evidence consumption; current-main model-effort launch plumbing and projected-transcript behavior are preserved. Cross-host recovery, eviction-race, lease cleanup, exact-limit, and authorization checks pass. Trial outcome authority is unchanged. Concurrency cap (2026-10-01): the incomplete-round paragraph names the confirm's cap; read against CompleteRoundAction in benchmarks-index.tsx; no outcome code changed. Earlier: Complete this round visibility (2026-10-01): the incomplete-round paragraph names the primary action under the progress line, read against IncompleteRoundProgress in benchmarks-index.tsx; no outcome code changed. Earlier: Custom benchmarks, layer 3 benchmark pages (2026-09-30): benchmarks-index.tsx gains a Mine section and the task workbench an Edit control; no outcome code changed. Earlier: PR 576 review round (2026-09-30): corrected the task-list key slot to the forked lineage filter it is, read against hooks.ts; no outcome code changed. Earlier: Custom benchmarks, layer 2 fork UI (2026-09-30): benchmark-detail.tsx gains row Fork and Fork selected, dataset-client.ts the primary taxonomy keys, hooks.ts a forked lineage slot in the task-list key; no outcome code changed. Earlier: Custom benchmarks, layer 1 API (2026-09-30): openapi.json gains the custom benchmark, fork and private-version routes and custom_benchmark_id on run groups; confirmed no classification or projection code changed. Earlier: Community leaderboard section rewritten for communal rounds, contributor credit and every-viewer progress; re-read against dataset_leaderboard.py and benchmarks-index.tsx."
  status: pass
stale_after: "2027-09-04"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/platform-gateway.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
depends_on:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
covers:
  - "infra/control-plane/dev/protected_evidence.tf"
  - "web/src/components/job-logs.tsx"
  - "web/src/modules/host.tsx"
  - "web/src/app/(app)/tasks/[[]id]/job-logs.tsx"
  - "services/api/src/ge_api/cli.py"
  - "web/src/modules/verifier-panel/module.tsx"
  - "services/api/openapi.json"
  - "services/api/src/ge_api/services/trial_analysis.py"
  - "services/api/src/ge_api/services/runs.py"
  - "services/api/src/ge_api/services/trial_policy.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "services/api/src/ge_api/routers/runs.py"
  - "web/src/data/dataset-client.ts"
  - "web/src/app/(app)/benchmarks/[[]id]/benchmark-detail.tsx"
  - "services/api/src/ge_api/services/reward_policy.py"
  - "packages/ge-core/src/ge_core/harbor/attempt_outcome.py"
  - "services/api/src/ge_api/services/results.py"
  - "services/api/src/ge_api/services/evaluation_config.py"
  - "services/api/src/ge_api/services/evaluation_config_backfill.py"
  - "services/api/src/ge_api/services/attempt_outcome_backfill.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "packages/ge-core/src/ge_core/harbor/reward_details.py"
  - "services/worker/src/ge_worker/ingest.py"
  - "web/src/data/runs-client.ts"
  - "web/src/data/runs-hooks.ts"
  - "web/src/data/hooks.ts"
  - "web/src/app/(app)/benchmarks/benchmarks-index.tsx"
  - "web/src/data/trial-stream.ts"
  - "web/src/app/(app)/runs/runs-activity.tsx"
  - "web/src/app/(app)/runs/runs-surface.tsx"
  - "web/src/app/(app)/runs/runs-table.tsx"
  - "web/src/app/(app)/runs/stage-tone.ts"
  - "web/src/app/(app)/runs/run-link.ts"
  - "web/src/app/(app)/tasks/[[]id]/workbench.tsx"
---

# Run Outcome Classification

Runs-page headers omit internal SPEC badges, and run-group concurrency copy omits the subscription-setting parenthetical.

Harbor reports a job as succeeded when its pipeline ran. That is not the same
as "the agent answered and the grader judged it". Ticket 166 introduced one
classification, decided once at ingest and read everywhere else, so the run
list, the run-group panel, the trial page and the persisted rows all agree.

The task workbench has Transcript, Grades, Logs, and Outputs tabs. It selects
Logs when either the job failed or the transcript reports an error, showing
retained stdout/stderr or its availability explanation without needing an agent
trajectory. Outputs lists every retained file and archive member the agent's
run left behind, previewing Markdown inline — the trial page's own component
(`TrialOutputs`), shared rather than duplicated, so a workbench reader sees the
same collected answer a reviewer sees on the trial page. Readers mount only
while their tab is selected; credential-redaction protections still apply. A
grading-retry control sits in the run toolbar beside the agent and model
chips, offering "Retry grading" when the server marks the trial's grading
failure retryable and naming why not otherwise.

The published task file preview is catalog inspection only. Reading a bundle
file creates no execution, trial evidence, grading event, or outcome projection.

## The classification (decided at ingest)

`ge_core.harbor.attempt_outcome` reads the trial document and its evidence:

| Outcome | Meaning | Where it shows |
| --- | --- | --- |
| scored | the verifier produced reward dimensions | reward rows `scored` |
| scored + `no_answer` | the verifier scored **0** without judging because the agent gave no output (every retained detail has an explicit numeric 0, an empty criteria list, and a string note saying "judge not invoked"); mixed graded/unjudged or incomplete details never classify the whole trial as `no_answer` | `score_reason = no_answer`; "no answer" chip |
| failed attempt (agent) | the agent phase finished without one model call (`agent_no_model_calls`), the VM raised before the run (`agent_environment_error`), or an image could not be pulled (`environment_image_unavailable`) | `_ge_attempt_outcome = failed`; reward rows rewritten to `errored` / `agent_failed` |
| failed attempt (verifier) | the judge could not grade (`verifier_not_scored`, retryable as-is; `judge_credential_unusable` and `judge_model_unsupported`, not retryable as submitted: the credential or the model must change) | same, phase `verifier` |
| void | Harbor raised and no reward exists | `exception_type` set, reward null |

Rules that keep it honest:

- **Unknown proves nothing.** Zero usage counters conclude "no model calls"
  only when every counter is present and zero, or when the gateway's own
  count of *answered* requests for the job is zero. A request the provider
  refused (`failed_requests`) reached no model and is not evidence.
- **Typed subscription-CLI model steps can prove execution.** Some subscription
  harnesses retain zero usage counters even after real model work. When no
  gateway count or separate batch agent record is authoritative, a retained
  ATIF step with `source = agent` and a nonempty `model_name` proves a model
  call. Free-form text and tool steps do not. An explicit gateway count of zero
  remains stronger evidence and still classifies the agent phase as failed.
  The reader uses the platform's 64 MiB ATIF bound. For split Batch regrades it
  reads the attested source agent trial's trajectory, never the grader trial's
  model activity. Ordinary filesystem ingestion may retain a trajectory count
  for diagnostics but cannot use it for classification: the Batch phase-tree
  digest or an explicit admin CLI import must authorize that evidence. The explicit
  existing-publication inventory uses that same admin import rule during its
  completed-grade preflight, before uploads; typed calls can refute zero usage,
  while absent/tool-only steps and interrupted trials still fail their gates.
  Paired analyzer imports use the same authorization. Numeric public projections
  withhold analysis diagnostics while retaining typed call counts internally for
  this classification.
  Only positive counts needed to rescue zero usage bind source evidence.
  Positive or incomplete usage remains independent of optional ATIF.
  Admin-authorized legacy and host-attested same-trial counts pin the exact
  bounded ATIF SHA; apply refuses
  changed/deleted/symlinked source evidence and verifies the staged snapshot
  before uploads. A cached count alone cannot authorize a changed snapshot.
  The existing Batch source-agent phase path remains separate; the grader trial
  trajectory is never used as a substitute for its agent execution.
  Positive retained Batch calls needed to rescue zero usage revalidate the phase conjunction and retained phase
  digests, receipt, count, and source-agent SHA at planning and after copying,
  before any public or private upload. Grader ATIF is never substituted.
  Planning groups matching original phase roots and expected attestation hashes,
  validating every candidate once. Each upload still revalidates freshly.
  Typed-authorized full snapshots also pin the copied result/lock digest before
  CAS; unrelated full-snapshot defaults are unchanged.
- **Gateway evidence is job-scoped; gateway cost is owned by one trial.** The
  gateway meters a job key. Every trial of the job reads the job's request
  count as evidence that a model was reached (so a multi-round job with
  zero-counter harnesses is not failed wholesale), but tokens and spend are
  merged into a trial only when the job has exactly one.
- **Canonical model identity survives ephemeral routes.** User-funded gateway
  jobs execute through a transient LiteLLM deployment alias, but ingest replaces
  that alias with the admitted provider model in `agent_info`, `model_name`, and
  `resolved_model_name`. Results remain comparable across repeated submissions
  and never expose the internal route alias as the evaluated model.
- **A failed attempt's numbers are retained, not scored.** The verifier's
  values stay in the document; the reward rows become `errored` with kind
  `agent_failed`, and an aggregate reward-error sidecar for the same
  dimension is redundant, never a conflict.
- **A Batch grader attested incomplete still names why.** `batch_grader_incomplete`
  is invalid evidence, so its sidecars are never scored; the loader reads its
  `verifier/test-stdout.txt` for diagnosis only, and the attestation carries the
  judge's own refusal line (for example a provider refusing the judge model for
  a ChatGPT-plan Codex credential) instead of the generic "batch grader did not score".
- **Every failure detail is scrubbed** before it is persisted or shown.
- **The job follows its trials.** A Harbor-succeeded job whose every retained
  trial has an attempt failure or a Harbor exception is demoted to `failed`.
  Pure GE attempt failures keep the first trial's explicit classification.
  Any set containing an ordinary Harbor exception uses the existing aggregate
  terminal failure classifier, so stage and retry policy do not depend on
  whether a marked failure or an ordinary exception sorts first.
  This includes local Docker image-pull failures before agent startup, even
  when Harbor exits zero. The durable terminal checkpoint also becomes `failed`.
  Empty trial sets and mixed jobs containing a trial without failure evidence
  retain their existing status; trial evidence and scores are not rewritten.
- **Outcome and retryability are decided separately.** `_record_terminal_failure`
  sets `failure_stage`/`failure_reason` as above, then narrows
  `failure_retryable` through 182's retry-policy registry
  (`ge_core.retry_policy.RETRY_POLICY_REGISTRY`): a runner-reported reason
  (e.g. `capacity_unavailable`) is retryable only where the registry names
  it for that stage, and a runner may narrow that decision (report `False`)
  but never widen it. A job demoted by its own attempts keeps Harbor's
  attempt-level `retryable` bit verbatim -- a different vocabulary and trust
  boundary than a runner's infrastructure-failure reason.
  A GCP Batch phase whose job ends FAILED reports `batch_job_failed` under its own
  phase (not in the registry, so never automatic); the runs table labels it
  (`FAILURE_REASON_LABEL`) and an operator retry of a grader regrades (2026-09-30).
- **A job whose result processing is exhausted still gets a classification**
  (ticket 445). `_finalize_terminalization_failure` runs when
  `terminalization_attempts` reaches `max_attempts`, a path that never calls
  `_record_terminal_failure`; it stamps stage, `terminal_result_processing_failed`
  and `failure_retryable` false when nothing else classified the job. Never
  automatic, so nothing relaunches spend; the operator may rerun it as a
  `platform_failure` or, when `terminal_status` is `SUCCEEDED`, recover the finished
  result for free (run-submission.md). Trial analysis resolves its source trial
  through `resolve_job_trial` (`services/api/src/ge_api/services/trial_artifacts.py`), so a batch source is read from the lane bucket
  when this host does not hold the run directory.
- **One authoritative trial per retained attempt.** `authoritative_trial`
  excludes a trial once a successful replacement of it exists, and excludes a
  replacement trial once a later successful replacement of the same original
  exists, so repeated regrades never double-count one agent attempt in run or
  dataset grade queries.

## Two axes, never summed

A run group reports two partitions of the same children:

- **Task axis** (`progress`): jobs by status. `failed_count` counts jobs,
  including jobs that never produced a trial (capacity, configuration) and
  jobs demoted by their trials.
- **Trial axis** (`attempts`): trials by outcome (`scored`, `no_answer`,
  `failed`, `void`, `unscored`). `complete_count` is their sum; `total_count`
  is the planned trial count.

A demoted job appears in both axes once each. The UI shows each axis's own
failed count and never adds them. Drill-down from a child or a lineage entry
goes to the exact run (`/tasks/<task>?job=<job>`), and a lineage chip is toned
by the execution's status, not by current/replaced.

## Run-facing projection

The API run service projects retained trial IDs and reward summaries. Shared
`trial_policy.py` excludes a predecessor only after a successful retry has
produced a replacement trial. `reward_policy.py` prefers the `reward` dimension,
then the highest available dimension for display; run summaries aggregate those
retained values. This presentation policy does not recompute Harbor metrics.

Every newly ingested trial also projects a public-safe evaluation configuration
from the retained result: resolved model and provider, harness and observed
harness version, credential funding source, reasoning effort, admitted
performance-affecting agent options, runner-selected environment type/source-build
posture, and the job's judge backend/model/effort selectors. A task-default judge
with a credential also records that credential's public provider. Direct
subscription CLIs validate the requested route against their provider registry;
persisted `JobGatewayRoute` presence proves gateway delivery independently of who
funded it and selects the runner's harness-specific agent channel plus
OpenAI-compatible verifier channel. The canonical JSON document and its SHA-256
digest are stored together; missing harness/model identity, a moving Anthropic
alias, malformed options, incomplete gateway environment, or any untracked kwarg
leaves both null because compatibility cannot be proven. An omitted agent or judge
effort is recorded explicitly as `provider_default`, while an absent judge is
`task_default`. Credential identifiers, worker lane, paths, registry coordinates,
and rejected option values are never part of this public identity.

A harness version pinned through the release row's Harbor kwarg (see
[Harness release catalog](harness-release-catalog.md)) is not an agent option: the
projection lifts it, and agy's `version_digests`, out (`HarnessRelease.pin_kwargs`) before option admission and keeps the trial comparable
only when the pin passes the row's shape check and equals `agent_info.version`,
which Harbor echoes from the pin. A pinned trial therefore groups under its
release exactly like an unpinned trial that observed the same version.

Ingest also reads the trajectory's own `agent.version`. It is stored as
`trials.reported_agent_version` only when the harness's release row self-reports,
the trajectory's `agent.name` is the trial's CLI, and the value passes the row's shape check after the run-credential scrubber, so
a gemini-cli echo is never recorded as evidence. `trials.agent_version_check`
holds `match`, `mismatch` or `unverified` for a pinned trial (the pin is read only
from a `config.agent` entry naming the trial's CLI; it is compared only when it equals the stored
`agent_version`, which Harbor echoes from it, and is `unverified` when it does not) and null only for an unpinned trial
(migration `465a1b2c3d4e`, whose checks are added NOT VALID and validated after a commit, so the scan never holds the add's exclusive lock on `trials`); `TrialRead` returns both. The label stays the pinned
version: a mismatch flags the trial and does not regroup it. A batch two-phase trial
reads the report from its agent-phase trajectory, not the grader's; a trajectory that
is not valid UTF-8 counts as no report. In the web, a
terminal streamed transcript keeps the recorded version fields it would otherwise drop, whether or not the trial was pinned; a trial watched by its live reference looks its recorded row up under the ingested id its terminal event names, without putting the page back into loading.
A `numeric-grading-v1` projection of a real agent's trial keeps only its admitted pin from `config.agent` (a nameless entry read as the trial's own CLI, as ingest reads it), so a CLI-imported pinned trial still gets its verdict.

Historical judge selectors pass through the same closed value registry used by
current submissions, so an obsolete or unsafe present value leaves the trial's
configuration and digest null instead of becoming a default or public output.

`RunRead.evaluation_configurations` exposes the distinct identities found across
the run's authoritative trials. It is plural so a mixed historical job stays
visibly mixed instead of being assigned a guessed common configuration;
`evaluation_configuration_unresolved_count` separately reports authoritative
trials whose identity could not be proven. The `evaluation-config-backfill`
command projects the same identity from retained historical trial payloads and
job selectors, defaults to bounded 500-row cursor pages, and leaves unresolved
evidence null. Malformed historical payloads are isolated to their row instead of
aborting a page. It locks each affected job row before reading judge selectors and
keeps that lock through the conditional trial update; its compare-and-update guard
also skips a row if live ingestion changed the retained payload after the page
read. This identity is the strict grouping key for suite leaderboards: a funding
source, resolved model, harness-version, or reasoning-effort change always
separates results. A runner-bound Codex or Antigravity OAuth file remains
comparable when Harbor retains a masked path only if the job's agent credential
provider matches the harness; the path itself is never identity or public output.
Distinct agent and judge credentials remain comparable because the runner delivers
them through separate role channels, so the judge credential never reaches the
contributed agent container. Historical GCP runs submitted before 2026-09-22 remain
unresolved because they predate the metadata and Compose host-control guards. A fresh run remains intentionally unresolved when one
gateway key exposes a distinct judge model; a grader-only replacement remains
eligible because no agent phase receives that capability.

`RunRead.reasoning_efforts` is a narrower display projection. It prefers the
authoritative trials' retained agent kwargs, then falls back to submitted Harbor
agent entries. It admits only the union of reviewed provider reasoning vocabularies
and emits `provider_default` when no tier was supplied. This lets a historical
explicit tier remain visible after a harness registry changes without making that
run comparable; malformed kwargs and values outside every reviewed vocabulary emit
nothing rather than publishing unvalidated input. Together with the configured
model and harness lists, it remains available when the full evaluation identity is
unresolved for an unrelated judge or credential reason and exposes no arbitrary
kwargs. The completed-runs view unions submitted model and harness targets with
resolved configuration labels, keeping unresolved targets visible without
repeating targets already represented by resolved configurations.

A self-hosted run never resolves an evaluation configuration, so `RunRead` also
carries `model_quantization` and `model_reasoning` (`supports`, `default_effort`)
read from its frozen `job_gateway_routes` row, null for any non-self-hosted route.
The completed-runs view appends `· <quant>` to the submitted alias unless the
alias already ends in the quant, and replaces `provider default` with the model's
stated reasoning: `model default: <effort>`, `model default (reasoning)`, or
`model default`.

Run the backfill repeatedly with the printed `--after` cursor until no next page
is printed, retaining each report. Then verify `malformed = 0` and reconcile the
projected plus intentionally unresolved totals against the dry run:

```sql
SELECT
  count(*) FILTER (WHERE evaluation_config IS NULL) AS unresolved,
  count(*) FILTER (WHERE evaluation_config_digest IS NOT NULL) AS projected,
  count(*) FILTER (
    WHERE (evaluation_config IS NULL) <> (evaluation_config_digest IS NULL)
  ) AS malformed
FROM trials;
```

The run list (`list_runs`, `GET /runs`) leaves out a run whose files an admin
purged (`job_submissions.purged_at`, ticket 455) unless `include_purged=true`.
That is a list filter only: the row, its trials, rewards and spend are unchanged,
so no classification, reward summary or benchmark total moves when a run is purged.
Only failed and cancelled jobs with no graded trial can be purged, so a purged run
never held a result this page classifies (`okf/architectures/run-submission.md`).

Completed-trial analysis readiness, launch, and result lookups load the retained
source job through one loader (`_load_job` in `trial_analysis.py`) that reloads the
row with its credentials and gateway route in a single awaited query, so an expired
identity-map instance never lazy-refreshes under asyncpg (PR 238). A gateway-routed
source job is reported `unsupported_route`; a job without a retained model, `model_unknown`.

Batch result ingestion strips reserved fields, scrubs, and deduplicates its agent
and model identities, then takes transaction-scoped advisory locks from a fixed
set of deterministic stripes: every agent stripe first, then every model stripe,
with each group sorted by lock key. Historical
CLI-run backfills apply the same protocol across every pending trial and analysis
before their per-dataset transaction begins projection. Concurrent paths therefore
acquire the same stable, domain-separated stripes in the same order even when
source trials reverse those identities, while lock-table use stays bounded. The
normal per-trial upserts stay
inside each trial savepoint, so malformed trials retain quarantine behavior without
leaving orphan identity rows.

CLI-run apply is also a convergence operation for an exact existing import.
Planning still requires the same source job, trial, canonical task, digest,
provenance, and attribution. Once those immutable identities match, apply
re-ingests the retained source and updates its projection in place. This lets a
classifier repair correct historical rows idempotently without deleting or
recreating their provenance records. Replay retains the original submission
principal, cost ownership, and terminal analysis timestamp even when another
administrator invokes it later. The admin-only CLI apply is also the explicit
operator trust boundary for historical subscription trajectories; it creates
or verifies the durable `CliJobImport` provenance in the same transaction.

Historical CLI snapshots are durable in shared content-addressed object
storage, and the store is their only copy. Since SN-U9 a CLI import records
`JobSubmission.output_dir` as `cas:<digest>`; an older row keeps the importer
host's absolute path, whose `sha256-<hex>` leaf `ge_core.bundle.task_reference_digest`
reads as the same digest. Either way `run_outputs.job_output_reference` returns
the stored snapshot, and since SN-U7 the artifact readers serve it from its
layer manifest, streaming each file through the verifying reader: no
`bundle_root/trial-artifacts` cache exists and nothing is materialised on the API
host. Non-content-addressed runner paths keep their local behavior. Imported runs are
shown as recorded trajectory playback; this recovery does not synthesize live
events or alter outcome classification. Completed-trial analysis reads the same
stored snapshot before assembling its scrubbed analyzer input.

### Protected historical evidence projections

Explicit existing-publication inventory accepts completed finite grading only
when exact paired analysis evidence retains both canonical checks,
`reward_hacking` and `task_specification`, with Harbor-supported outcomes
(`pass`, `fail`, or `not_applicable`). This condition is independent of whether
snapshot policy is `full` or `numeric-grading-v1`; ordinary unscoped inventory
keeps its existing admission behavior.

`numeric-grading-v1` separates original evidence from display evidence without
recomputing the retained headline reward or converting a failed verifier into a
score. Non-aggregate reward errors are refused before diagnostic projection.
The original source hashes and complete private snapshot, including the exact
selected source analysis report, are retained.
The public grading derivative contains recognized numeric headline rewards and
an explicit diagnostics-withheld marker, with no invented clause-level results.
The durable public `TrialAnalysis.report` contains the two supported check
outcomes without summary, explanations, or rich reference diagnostics. Authorized artifact routes recover available original analysis traces and final
messages; the derivative alone omits them. Genuine real-agent traces remain
available with the ordinary credential scrubber. Replay must retain the same
policy, role, and actual private/public layered-manifest digests; drift is
rejected before upload rather than silently rewriting existing projection data.

## Backfill

Trials ingested before the classification existed keep their stored document.
`ge-ingest attempt-outcome-backfill [--dry-run] [--job-id] [--limit] [--after
<trial-id>]` applies `classify_agent_phase` to those documents (agent phase
only: verifier stdout was not retained), rewrites their scored rewards to
`errored`, and is idempotent. Pages are keyed on `trial_id`: a bounded run
prints the `--after` cursor for the next page, because scored trials never
gain the outcome key and would otherwise pin `--limit` to the same first page.
It was run once for the d29caaad group that motivated the ticket.

## Evidence status — 2026-09-05

This is the implemented ingest and presentation contract, not an assertion that
every historical row has been reclassified. Backfill scope and retained evidence
remain explicit. Gateway attribution across trials/phases and harnesses that
under-report usage remain follow-up work in private Tickets 174 and 177. A
schema-check verification label does not prove a new live run.

## Benchmark completed-grade results (2026-09-07)

The benchmark Tasks view shows one row per completed graded job, with date,
model, harness, best primary grade, retained trial count, recorded cost, and
links to each retained trial. It no longer mixes recent activity into results
or combines jobs into a model/harness leaderboard. A real graded zero remains
visible; a no-answer zero does not establish a completed grade.

The benchmark detail page labels its second task-taxonomy axis Capability in
the facet group and task table. This display change leaves completed-grade
selection and run projections unchanged.

The benchmark-library card's **Show leaderboard** disclosure renders only the
strict community leaderboard, which admits complete-publication rounds with a
comparable persisted configuration identity. Each row averages one primary
score per task for one completed round; later complete rounds retain their own
ordinal. The disclosure also identifies the earliest reachable comparable
incomplete round among those with the greatest task coverage, whoever ran it, links every
public task it still needs, and lets the viewer navigate to each less-complete
reachable round. Individual
completed graded runs remain on the benchmark detail page and do not turn the
library card into an activity feed.

The Tasks view can expand every task on the visible membership page at once.
It keeps the **Show all graded runs** control beside the task table while the
run launcher is open, so selecting tasks does not hide the bulk result view.
The launcher mounts on the first task selection and then stays mounted, hidden
while no task is selected, so unselecting every task keeps its harness, credential
and model picks (keyed by benchmark and user).
Its first pages come from one bounded `POST /runs/by-tasks` read: the server
applies the same visibility and completed-grade predicate per requested task,
fetches one look-ahead row to report `has_more`, and caps both task count and
total requested rows. Completion eligibility is materialized once across the
requested tasks before their per-task limits are applied. The route serializes
reads per principal, admits at most four process-wide, and applies one ten-second
deadline to slot wait plus query and hydration; expiry returns `503` with a
one-second retry hint. Later pages keep using the ordinary task-filtered runs
read. Expansion changes presentation only; it does not select tasks, create
runs, or combine grades across tasks. Each row renders its persisted evaluation
configuration, including reasoning effort, and labels unresolved historical
identity rather than inferring it from the current catalog. Run and leaderboard
responses derive their configuration digests from only the fields each response
publishes; persisted environment and judge-provider values cannot be recovered
from the public digest, and hidden-only variants collapse to one public identity.

`completed_graded_run()` in `trial_policy.py` is shared by dataset
`scored_run_count`, membership `run_count`, and opt-in `/runs?graded_only=true`.
The generated OpenAPI contract exposes this optional filter with a default of
`false`, preserving the all-status Runs API for existing callers.
It requires a succeeded Harbor job with at least one authoritative trial and
no incomplete authoritative trials. The count of all persisted trials must also
match Harbor's positive `n_total_trials`, so unreadable or quarantined results
cannot disappear from the completeness check. Superseded trials count toward
this inventory but are excluded from displayed grades. Each retained trial must have finished,
carry eligible grade provenance, have no exception or failed/no-answer
classification, and carry an explicit
scored primary `reward` with no errored reward dimensions. Filtering precedes
pagination and composes with the existing caller visibility policy. Missing
historical evidence is not inferred from a numeric zero or rewritten here.

Eligible grade provenance includes host/batch-attested trials and
`legacy_unverified` CLI task-run imports whose durable `CliJobImport` record
matches the job, source trial, and canonical task. The principal clarified that
completed CLI grades belong on benchmarks without requiring receipt re-import.
This is a display eligibility rule: it does not upgrade their evidence authority
or change the separate attestation requirements for run-group comparison.
Unmatched legacy rows, missing evidence, and explicitly invalid/absent evidence
remain excluded. Analysis projections stay attached to their source trial and
are not counted as separate benchmark task grades.

A read-only check on 2026-09-07 found 164 imported task attempts (158 succeeded,
6 failed) and 164 attached analyses. The revised predicate admits all 158
successful task imports, versus zero before the change, with no data rewrite.

The dedicated Runs views keep their all-status activity and diagnostics. Their reward cells explicitly say `not graded` for missing grades and `error`
for failed runs, including historical failures carrying a numeric reward. The
new filter defaults off, and no launch, retry, ingest, or stored result behavior
changes. Python integration tests exercise the shared predicate and counts;
web tests exercise individual rows, zero grades, links, and paging.

A read-only check of the ticket's Apex Agents task found three historical zero
scores: one `batch_attested` result with seven criterion grades and two
`invalid` results carrying `verifier_isolation_unproven`. The attested zero is
eligible; the invalid results remain available through Runs. Missing authority
and legacy rows without matching CLI task-run provenance remain excluded.

While the benchmark Tasks view is visible, membership grade counts and the open
graded-results page refresh every 30 seconds, including initially empty results.
This opt-in polling stops on unmount and does not poll taxonomy, corpus, or other
benchmark queries. The shared Runs hook retains its existing active-row polling
for callers that do not opt in.

## Community benchmark leaderboard

`GET /datasets/{dataset_id}/leaderboard` assembles community trials into complete
rounds without requiring one formal run group. Eligible trials satisfy the shared
completed-grade and authoritative-retry policy, match the publication's exact
task id and digest, belong to a public task, and carry a resolved
evaluation-configuration digest. Ranked complete rounds are therefore the same
public view for every caller; ownership and admin access do not admit private
trials. Rounds are communal (2026-09-30): ordinals are assigned per configuration
digest and task across everyone's public, authoritative, resolved-configuration
history, under one `round_pool` key (`community`; a solo-round option would change
only that key). Failed, invalid, and otherwise ineligible attempts therefore
consume no scored-round position. Ordering anchors an agent
retry chain to its root job's earliest trial finish, so a successful retry fills
the position its failed predecessor could not score. A regrade likewise keeps
the original attempt's submitter and position. Importing older eligible history,
or a retry of an older root, can shift later scored ordinals for everyone, since
rounds are recomputed from currently eligible trials. At each ordinal, only
completed graded trials feed the aggregate. A snapshot is returned only when one
ordinal covers every published task, so a failed run or a private required task
cannot suppress or produce a complete score. Each round lists `contributors`:
the root job's submitter and task count, largest first, named by
`contributor_label` (display name, else "Contributor"; no submitter, including a
removed user, reads "Imported"; never an email or id).

Incomplete progress is separate and actionable: every viewer gets the communal
rounds, and a round is offered only when every missing task is visible to that viewer.
An ineligible attempt leaves its task missing instead of hiding the entire
configuration, so a later eligible score can fill that scored-round position. The
response gives the exact number and selected offset of reachable incomplete rounds;
the missing-task total is exact while ids and names use their own bounded page. Its
configuration includes the agent and judge credential-source categories, optional
judge provider, and persisted digest a contributor needs to add to the same round
(principal decision 2026-09-30: route categories are not secret on an open
platform); it never includes a credential identifier or secret. Since 2026-09-30
the site shows the leaderboard only to signed-in members (the visitor benchmark
detail is gone), though the API also answers a caller with no credential.

Rows rank by mean primary `reward`, then completion time. They expose model,
provider, model and judge quantization, harness/version, reasoning effort, judge
selectors, snapshot number, full-lineage attempt/regrade count, imported-evidence
count, and completion time. The library also renders every admitted agent option
and exposes a domain-separated digest of that public projection on the row, so
identities that differ only by a public judge or option field never look
identical while omitted credential and environment categories cannot be tested
against the persisted digest. Cost and runtime are summed from the trials that
report them and carry explicit coverage counts, so missing optional telemetry does
not erase a valid score or masquerade as complete metadata. Ranked rows credit
contributors by `contributor_label` only; credentials, funding route, and worker
lane are absent from them. The
benchmark library opens this table inline from each card and labels partial
cost/runtime coverage. The client walks at most the top 1,000 completed rounds
into one inline table without pagination and labels a truncated total. It accepts a multi-page read only after two
consecutive passes return the same ordered public row payloads, restarting when
a concurrent completion or regrade changes them. The response exposes no row
identifier; the stateless table uses a position-scoped render key. Previous and
next controls select among the communal incomplete rounds,
reset the independent missing-task page, and clamp a stale selection after its
round completes. The panel's primary (accent) "Complete this round" action sits
directly under the round's progress line; its confirm takes an "At most N at a time"
cap, pre-filled with the subscription default when the round rides one.

The leaderboard executes its ranked page, exact total, communal progress, and
bounded missing-task page in one statement so the lineage and round aggregate is
materialized once per request. Admission happens before the first database read:
one request per principal and four per API process may enter, and the complete
read has a ten-second deadline. A timed-out read returns `503` with
`Retry-After: 1` instead of retaining a pool connection.

## Legacy no-answer repair

A trial ingested before score-reason classification can retain a scored zero
and an attested verifier note saying no judge ran, while `_ge_score_reason` is
absent. The trial panel's legacy-note fallback recognizes that state; SQL
benchmark counts require the durable classification.

Use `ge-ingest attempt-outcome-backfill --include-score-reasons --job-id <id>
--dry-run` to inspect a specific job, then omit `--dry-run` to apply. This opt-in
repair uses the shared score-reason classifier and the bounded, scrubbed retained
artifact reader. It only labels unclassified host/batch-attested trials from a
complete readable collection of root and step verifier details. Step dimensions
use the same namespace and duplicate rejection as ingest. Descriptor-relative
reads refuse symlinks, unsafe files, collections over 4 MiB or 1,000 steps, and
steps with missing details. Missing, malformed, truncated, or
unattested evidence cannot establish no-answer status. Existing score reasons
are preserved. Original reward rows and trial history remain unchanged; the
completed-grade filter excludes the new `no_answer` label. The existing host END-observation/HMAC or Batch phase digest inspector must
revalidate the retained tree, and file identities are rechecked afterwards so
changed bytes cannot supply the classification. A conditional JSONB update
adds only the score-reason key and skips payloads changed during evidence reads.
That same update checks stored rewards: at least one scored zero, all dimensions
represented by the details (plus Harbor's root `reward` aggregate alias), no
nonzero/errored rewards, and no persisted criterion rows. Dry runs use the same
predicate. A grade changed during evidence reads therefore prevents repair.
A second pass makes no further changes. The command's existing agent-failure backfill still runs;
its dry-run report lists that separately from no-answer labels.

The verifier panel displays **not graded** as the headline for structured or
legacy-note no-answer evidence, retaining the verifier's raw dimension detail.
Legitimate zero grades continue to display 0.00; mixed judged/unjudged dimensions
and nonzero aggregates keep their headline score. Exception-bearing void trials
retain their dash even if stale structured or legacy no-answer evidence exists. The opt-in scan preserves the
existing agent-failure candidate set; use `--job-id`, `--limit`, and `--after`
to bound operator work. Known classifications and unattested trials skip file reads.

The seven initial manual labels were removed after review found that their
retained Batch phase trees no longer match the recorded digests. Their notes
still say the judge did not run, but the automated repair cannot establish
attested provenance until that historical evidence is reconciled. No reward
rows or other payload fields were changed by this rollback.

## Preserve source scoring at conversion (principal decision, 2026-09-07)

A task's numeric reward must preserve its source scoring contract. Binary rubric
criteria do not imply a binary task score. Harbor reads numeric verifier outputs;
it does not impose an all-or-nothing primary reward or require the range 0–1.
Do not compensate for a broken producer by globally preferring mean_score over
reward: a source-specific primary formula may include signed penalties or other
aggregation that a diagnostic mean does not represent.

The reported APEX-Accounting trial `0a297cd6-7939-4d9a-9a41-8d0940b043c3`
exposed two conversion defects. Its retained 16-criterion rubric gave the first
criterion weight 2 and the rest weight 1, then applied a threshold of 1.0 to
produce the primary reward. Eleven passing judgments became 12/17 = 0.7059 and
then reward 0. The exact source task has unweighted criteria: with unchanged
judgments, its source score is 11/16 = 0.6875. Merely displaying 0.7059 would
preserve the invented weighting and would not repair scoring fidelity.

The source is `mercor/apex-accounting`, revision
`bf5e8c99117b7ee763d79ad2c64563ac844d77d2`, task
`task_6140e09e1ce6482c8b4cfcdc007f758c`. All 16 ordered criterion IDs match.
Beast's mirrored `.source.json` pins that revision. Its Accounting `generate.sh`
calls the archipelago-to-harbor plugin's `convert_apex_accounting.py` followed
by `generate_tasks.py`. The latter explicitly assigned double weight by list
position. The shared apex, rubric-csv and reference-vqa templates imposed the
threshold; verifier-design instructions recommended the same incorrect default.

The plugin correction removes that positional multiplier, preserves partial
credit in those generic templates, and corrects the authoring instructions.
GE's separately tracked APEX adapter template must follow the same policy. Its
criteria already have unit weights; its primary reward now retains the rubric
mean. Actual Reward Kit aggregation must return 15/17 for fifteen equal-weight
passes, 11/16 for this trial's judgments, and retain the zero/full extremes.
Nop and oracle extremes alone cannot catch either conversion defect.

Existing artifacts, task digests and receipts retain their historical meaning.
Updating a generator does not repair published bundles or stored rewards.
Regenerate affected tasks from pinned sources, rebuild their verifier images,
then regenerate indexes and validation evidence. A shared-files sync does not
rewrite APEX criterion weights. A score-only recomputation from old judgments
needs separate provenance and is not a new judge run. Never silently rewrite
raw reward files or treat their old attestation as evidence for corrected scores.

Display score, completed grading, execution attestation and task validity remain
separate. Existing CLI provenance and no-answer/error exclusions still apply.
The primary-score selector also feeds CLI/server validity gates; a threshold
can conceal nop partial credit, so corrected tasks require fresh gate evidence.
Thresholds explicitly required by a source benchmark and separately named strict
metrics must be assessed by that contract, not removed by a global text replace.

Investigation and beast handoff:
`.notes/tickets/cleanup/benchmark-score-explanation.md`.

Sources:
- https://huggingface.co/datasets/mercor/apex-accounting/blob/bf5e8c99117b7ee763d79ad2c64563ac844d77d2/README.md
- https://huggingface.co/datasets/mercor/apex-accounting/blob/bf5e8c99117b7ee763d79ad2c64563ac844d77d2/data/dev.jsonl
- https://github.com/davidbzyk/plugins/blob/ad7bfb2/plugins/archipelago-to-harbor/scoring-fidelity.md

## Per-task source builds (GE-265)

Network initialization, builder creation, and explicit BuildKit bootstrap run
before recipe execution. Scoped client and token setup before later recipes stays
within the infrastructure failure boundary, including setup deadlines.
`TaskImageBuildSetupError` becomes `task_image_build_setup_failed`, retaining the
agent/verifier phase and marking startup failures or setup timeouts retryable.
The retry-policy registry maps this reason to `SANDBOX_STARTUP_LOSS` for agent
and grader jobs, subject to the existing retry count and spend limits.

Recipe failures and recipe execution timeouts remain `TaskImageBuildError`,
classified as `task_image_build_failed`, with the agent/verifier stage retained
and automatic retry disabled. It is an execution error,
not a completed zero reward. Source inspection and builds happen inside Harbor's
per-trial lifecycle so one invalid recipe does not cancel sibling tasks. The real
Docker fixture in `test_task_image_build.py` verifies that a good task scores while
a sibling with a failing Dockerfile has an exception and no verifier result.

## Logs are job evidence, independent of trial retention (2026-09-10)

The exact-run workbench displays retained job logs even when Harbor exits before
creating a trial. Terminal jobs no longer promise that execution details will
appear later. Runs with retained trials also expose execution logs in a separate
expandable panel; success, failure and cancellation do not gate access to them.
Completed Runs entries preserve their trial link and provide a separate owner log
link carrying the exact task and job identity.

The exact-run panel's status chip shows the job's sandbox stage (`placing`,
`acquiring_capacity`, `booting`, `running`, `grading`, or a pre-flight hold) with
the runs list's `stage-tone` colours, and falls back to the status and its
`STATUS_TONE` colour when there is no stage. Once a trial replaces the pending panel, the
workbench header carries the same stage chip, so `running` and `grading` stay visible. It reads `stage` from `GET /jobs/{job_id}`, which the page polls every second
until the job is terminal.

Draft run controls expose the same panel and preserve the exact job in the URL.
Reload verifies the job belongs to the selected draft revision before showing it.
A New run action exits that exact-job view so a completed run does not permanently
disable submission controls.

Optional log panels load only when expanded. The visible log panel polls while
active and supports explicit refresh after termination; failed pretrial panels
remain immediately visible.
It distinguishes missing output, oversized sources, read failures, withheld
subscription history and local execution still pending, labels tail previews,
and keeps agent/grader logs separate. The API authorizes submitter/admin access.
Reading these logs does not synthesize trials, infer scores, or rewrite historical
results. The GDP-PDF preflight failure reported in PR334 retained an agent log
with a required AGY_MODEL_EFFORT error despite producing zero trials.


## Protected repair outcomes

Completed evidence requires a finite primary `reward` and must pass ordinary
agent/verifier attempt classifiers before sanitization. A no-model-calls or
incomplete grader attempt cannot become scored by dropping execution diagnostics.
Retained originals use existing storage by default, with an optional storage
override. Immutable provenance includes the store namespace SHA; that identity
is not an assertion about sandbox access. Ordinary full ingestion stays unchanged.

## Native source compatibility

The explicit source contract includes approved Dockerfile frontends as image dependencies. A frontend requires an exact immutable approval and is selected by the builder through `BUILDKIT_SYNTAX`; recipe bytes remain unchanged. Compose `no_cache` is a strict boolean carried to the individual BuildKit invocation. Missing approvals or malformed option values remain source-contract failures, while frontend fetch/build errors follow the existing setup-versus-recipe classification. Supporting these options does not convert prior infrastructure-only failures into capability evidence.

## Criteria from any grader (451)

Criteria and grader reasoning used to exist only for RewardKit graders, because ingestion,
`trial_criterion_results` and the verifier panel read one file, `verifier/reward-details.json`.
The `apex-agents-v1.1` grader writes `verifier/grade_details.json`, so its trials showed a
score with nothing behind it (job `55380b97`, 2026-09-20).

`ge_core.harbor.verifier_details.VERIFIER_DETAIL_FORMATS` is the one registry of details
formats. A row names the grader's file, an optional companion file inside the task, and a
converter into RewardKit's document shape. Order is precedence: the first file present in a
verifier directory is read, and `reward-details.json` is first. Everything downstream
(`parse_reward_details`, the dimension-binding check, `classify_score_reason`, criterion rows)
is unchanged, so a new grader format costs one row. The CLI import path derives its retained
details file names from the same registry.

The `grade_details.json` row maps each `verifier_results[]` entry to one criterion on the
`reward` dimension: `verifier_id` is the criterion id verbatim (`gt_grades` joins on it),
`score` the value, `judge_grade` the raw verdict, `grade_rationale` the reasoning, and a
`status` other than `ok` an errored criterion carrying `message`. `scoring_results.final_score`
is the dimension score, so a universal penalty shows as the panel's existing "reported score
differs from its criteria" notice instead of being hidden. The criterion's wording is not in
the trial: it is `verifiers[].verifier_values.criteria` in the task's
`tests/grading_config.json`, joined by `verifier_id`; the judge model is that file's
`grading_settings.llm_judge_model`. Ingest reads that companion from the task the job names,
not from a host directory: `results._task_trees` loads each `cas:` task digest in the job
config through `load_manifest_tree`, fetching only `TASK_COMPANION_FILES` (derived from the
registry's companion paths) up to `MAX_COMPANION_BYTES`, so verifier details no longer depend
on whether a gate happened to materialise the task on this host
(`test_a_tasks_rubric_is_read_from_its_manifest_though_never_materialised`). A host bundle root
is read only when a caller names one (corpus ingest, the local lane); the implicit
`Settings.bundle_root` default is gone
(`test_no_host_directory_is_read_for_a_task_unless_a_caller_names_one`). For a remote lane
the trial directory itself is a path in the shipped `PhaseTree` (`okf/architectures/two-vm-gcp-batch.md`),
so an agent-failed GCP job is classified by the Batch rules (`batch_phase_not_succeeded`)
rather than from a tree on the worker (SN-U11).

A grader that writes a flat JSON array of checks needs no converter of its own (480).
`CheckListFields` names which field of each check holds its name, its verdict (a bool or a
0-1 score), and optionally an excluded flag, a weight and a detail object. `_check_list`
turns any such array into one dimension, `reward` by default. The criterion id is
`<index>:<name>`, and the name carries a capped summary of the detail values, so two checks of
one type stay distinguishable. The value comes from the verdict. An excluded check keeps its
verdict at weight 0, and its raw reads `pass, excluded` or `fail, excluded`. A verdict
of exactly 1 reads `pass`, exactly 0 reads `fail`, and a fractional score reads as its
number, so no binary verdict is invented for it. The dimension
score is the weighted mean, the panel's own recomputation, so it never shows the mismatch
notice. AutomationBench's `assertion_results.json` is the first row: `type`, `passed`,
`excluded`, `params`. Its score is the grader's `partial_credit` (passed over counted), and
`excluded` covers both author-excluded assertions and ones already true before the agent acted.
Because such a file is a top-level array, the details read accepts any JSON value, and the
two object formats refuse anything but an object.

Ingestion finds the task as `<bundle root>/<basename of the trial config's task path>`. The
recorded path itself is never opened: on a batch VM it is `/work/bundles/...`, and a trial
tree must not be able to point the reader elsewhere on the host. The bundle and the companion
file are resolved first, and one that a symlink leads out of the bundle root or out of the task
is not read. The bundle root defaults to the configured one, so no ingest caller can forget
it. A missing task yields criteria without descriptions, never a failure.

The verifier panel still prefers the RewardKit file. When the trial has none, it rebuilds the
same document from the stored criterion rows the trial read already carries
(`rewardDetailsFromCriteria`), so ingestion is the single path for every other format. A stored
criterion that errored was never judged: it becomes the dimension's note, not a failed criterion.

`ge-api verifier-details-backfill [--job-id] [--limit] [--after] [--dry-run]` stores criteria for
attested, non-failed trials that have none. A worker-local tree is re-attested before and
after the read, as the no-answer repair does. A tree the API fetched from the lane bucket
cannot be re-attested that way, because the batch attestation inspects the worker's two-phase
layout and the API holds one phase tree. It is trusted by content address instead: it was
read by the phase digest ingestion recorded, and the verifying reader checks the manifest and
every blob against that digest (SN-U7). The same holds for a tree recorded as `host_attested`:
the host checks passed at ingest, and a stored copy that matches the recorded digest is that
tree, so both backfills read it (`retained_evidence_validator`;
`test_a_host_attested_stored_tree_is_trusted_by_its_digest`,
`test_a_stored_host_attested_trial_reads_its_retained_evidence`). A worker-local tree is still
re-attested under its own authority. Both commands resolve trials through one admin resolver
in `cli._admin_trial_resolver`, built from settings alone (no identity services, which an OIDC
deployment cannot build without a principal repository) and wired with the object,
private-evidence and lane-output stores; each resolve opens its own session, because resolving
closes it before object I/O. So `attempt-outcome-backfill --include-score-reasons` opens stored
trees too (`test_the_outcome_backfill_command_opens_stored_trees`); without that flag it builds
no stores, so the database-only agent-failure pass never depends on storage credentials
(`test_the_outcome_backfill_builds_no_stores_without_score_reasons`). A job whose evidence is a
protected projection (`cli_evidence_policy.protected_projection`, e.g. `numeric-grading-v1`)
resolves to its private original, so neither backfill reads it: no public criteria and no
score reason (`test_a_protected_projection_never_backfills_from_its_private_original`,
`test_a_protected_projection_gets_no_score_reason`).

A trial counts as backfilled only when `storable_criterion_rows` accepts its details, the same
parse and dimension-binding check the write applies, so a dry run reports what a run would
store. Each trial commits on its own. A trial that raises is rolled back, reported as failed
and passed over, and the command exits 1. If the rollback itself fails the session is gone, so
the run stops there and names that trial as the place to resume from. With `--limit`, the report names the last trial it
considered, and `--after` resumes from it, so skipped trials cannot pin every page to the same
rows.

## Custom benchmarks alongside (2026-09-30)

Files this note covers changed for custom benchmarks
(`okf/datasets/custom-benchmarks.md`), not for outcomes. `openapi.json` adds the
custom benchmark, fork and private-version routes and the run group's
`custom_benchmark_id`. Classification and the run-facing projection are
unchanged; a run over a custom benchmark is an ordinary run group.

Benchmark detail rows gain Fork and "Fork selected". `CorpusTask` carries each
task's primary domain and capability keys for the fork dialog's prefill, and the
task-list query key gains a `forked` lineage slot (`forked`, `unforked` or empty)
for the My tasks Forks list.

The Benchmarks index gains a "Mine" section, and the task workbench an Edit
control for the owner's private task.

## Continuation runs (2026-10-02)

A retained trial whose agent kwargs carry a harness's continue-until-budget shape
(`admit_continuation_kwargs`) projects as `agent_options.continue_until_budget =
true` instead of those kwargs, so continuation and single-turn runs are separate
comparable configurations and the leaderboard prints the label. Any other
`continue_*` value leaves the configuration unresolved. Single-turn identities are
unchanged. `RunRead.continuation` projects the job config's record (`applied`,
`unsupported`; null for a single-turn run), and the completed-runs table adds
"continuation" or "continuation unsupported: <harness>" under Configuration.
