---
type: architecture
title: "Run Outcome Classification"
description: "How a trial's outcome is decided at ingest (scored, no_answer, refusal, failed attempt, void) and how a run group partitions it along the task and trial axes without double counting."
resource: "packages/ge-core/src/ge_core/harbor/attempt_outcome.py"
tags:
  - architecture
  - run-groups
  - ingest
  - outcome-truth
  - failure-fidelity
timestamp: "2026-10-12T12:58:57.515593+00:00"
status: stable
sources:
  - resource: "services/api/migrations/versions/20261127_score_cost_authority.py"
  - resource: "web/src/components/benchmark-freshness.tsx"
  - resource: "web/src/lib/benchmark-session.tsx"
  - resource: "web/src/lib/benchmark-query.ts"
  - resource: "web/src/lib/viewer-cache.tsx"
  - resource: "services/api/src/ge_api/services/cli_evidence_storage.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "services/api/src/ge_api/services/cli_evidence_policy.py"
  - resource: "services/api/src/ge_api/services/results.py"
  - resource: "services/api/src/ge_api/services/job_demotion.py"
  - resource: "packages/ge-core/src/ge_core/harbor/reward_dimensions.py"
  - resource: "packages/ge-core/src/ge_core/harbor/verifier_details.py"
  - resource: "services/api/src/ge_api/services/evaluation_config.py"
  - resource: "services/api/src/ge_api/services/evaluation_config_backfill.py"
  - resource: "services/api/src/ge_api/services/evaluation_config_lineage.py"
  - resource: "services/api/src/ge_api/services/dataset_leaderboard.py"
  - resource: "services/api/src/ge_api/services/custom_benchmark_run_scores.py"
  - resource: "services/api/src/ge_api/services/run_groups.py"
  - resource: "services/api/src/ge_api/services/attempt_outcome_backfill.py"
  - resource: "services/api/src/ge_api/services/replacement_failure.py"
  - resource: "services/api/src/ge_api/services/replacement_recheck.py"
  - resource: "services/api/src/ge_api/services/payload_patch.py"
  - resource: "services/api/src/ge_api/db/session.py"
  - resource: "services/api/src/ge_api/services/verifier_details_backfill.py"
  - resource: "services/worker/src/ge_worker/service.py"
  - resource: "services/api/src/ge_api/services/analyses.py"
  - resource: "services/api/src/ge_api/routers/analyses.py"
  - resource: "packages/ge-core/src/ge_core/harbor/team_evidence.py"
  - resource: "packages/ge-core/src/ge_core/harbor/trajectory_metrics.py"
  - resource: "services/api/src/ge_api/services/seat_cost.py"
  - resource: "services/api/src/ge_api/services/trial_projection.py"
verified:
  - by: "codex/benchmark-step-manifest-review"
    at: "2026-10-12T15:20:00Z"
    details: "Documented the existing server-side transport logging boundary beside the retained-grading client fallback."
    method: "Dependency-only: inspected the retained-grading fallback, its explicit UI diagnostic and api-transport connection logging; outcome classification was not re-verified."
    status: unknown
  - by: "codex/benchmark-grading-evidence"
    at: "2026-10-12T13:44:03Z"
    details: "Historical repair fills absent criterion descriptions and reasoning without replacing scores or admitting invalid evidence."
    method: "Read the amended verifier-details-backfill paragraph against the repair selection, immutable companion loader and idempotence tests; no full outcome audit."
    status: pass
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T14:20:00Z"
    details: "GE analyze review (2026-10-12): the trial page shows GE analyze only for a finished run that GET /jobs/{id} returns to the viewer (submitter or admin)."
    method: "Read the sentence against TrialRunAnalyze in trial-review.tsx (fetchJob, TERMINAL_JOB_STATUSES), routers/jobs.get_job (submitter-or-admin 404) and services/analyses.resolve_target (viewer_owns, _TERMINAL on upload); trial-run-analyze.test running, pending and unreadable cases failed before and pass after. The rest of the note was not re-read."
    status: pass
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T13:20:00Z"
    details: "GE analyze (2026-10-12): the analyses paragraph says nothing picks a run for the user any more, and the run-analyses section says the button reads GE analyze and the trial page offers it for its run."
    method: "Read both passages against analyze-control.tsx (default label, the removed AnalyzeTasks and AnalyzeBenchmark), trial-review.tsx (AnalyzeControl on runJobId), workbench.tsx and run-groups-table.tsx; client.test fetchTrialLinks and the analyze-control label tests failed before and pass after. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:14:40Z"
    details: "Attestation only (create with tasks, 2026-10-12): services/api/openapi.json gives POST /custom-benchmarks an optional tasks list; nothing this note describes changed."
    method: "Searched the body for custom-benchmarks, custom benchmark, tasks/append and benchmark creation, and read each hit: every one still holds, and none describes the create body. Not re-read otherwise."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T09:20:00Z"
    details: "Round report visibility (2026-10-12): a round analysis is open to all only while every run it read is its launcher's own (analyses.public_inputs); one that read another member's run, as an admin's launch can, is read and listed only by admins and its launcher."
    method: "Read the changed sentence against analyses.analysis_facts and list_analyses, plugin_inputs.public_inputs and ge_worker.plugin_runs.stage; test_a_round_report_that_read_a_private_run_is_for_admins_and_its_launcher, test_a_private_round_report_never_hides_an_older_public_one and test_inputs_are_public_only_when_every_run_read_is_the_launchers fail on the prior source. The rest of the note was not re-read."
    status: pass
  - by: "claude/runs-across-versions"
    at: "2026-10-12T03:55:07Z"
    details: "Runs across versions (2026-10-12): the by-tasks paragraph says the batch read covers every version sharing the requested task's org/name, and later pages use the task-filtered runs read with all_versions=true."
    method: "Read the Benchmark task-run batch paragraph against runs._graded_runs_by_tasks_statement (requested_versions CTE), list_runs (all_versions) and task-graded-runs.tsx (allVersions); test_runs_surface red then green. The rest of the note was not re-read."
    status: pass
  - by: "claude/repo-import-owner-trust"
    at: "2026-10-11T22:00:00Z"
    details: "Attestation only (trust removal, 2026-10-11): web/src/data/dataset-client.ts drops canTrust from RunReadiness; the body's sentence that CorpusTask carries run_readiness as runReadiness still holds."
    method: "web/src/data/dataset-client.ts drops canTrust from RunReadiness; the body's sentence that CorpusTask carries run_readiness as runReadiness still holds."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T16:46:01Z"
    details: "Attestation only (selection runs, 2026-10-11): web/src/data/dataset-client.ts adds fetchOwnTaskPage and hooks.ts adds useOwnTaskRows, the paged My tasks reads; nothing this note describes changed."
    method: "Read the dataset-client.ts and hooks.ts diff against origin/main; both add one read for the caller's own task versions and change no existing function."
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "In-app plugins (2026-10-11): new 'Analyses on a run' section on the workbench's Analyze run and suggestions, and the runs list launching over unfinished groups."
    method: "Read it against workbench.tsx, task-suggestions.tsx (indexedReportPath on tasks[<id>].report, else the summary) and run-groups-table.tsx with their tests; the rest of the body was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-10T23:30:41Z"
    details: "Attestation only (server credential check, 2026-10-10): services/api/openapi.json adds an optional repeatable allow query parameter to POST /bundles and POST /skill-overlays; nothing this note describes changed."
    method: "Server credential check (2026-10-10): searched the body for /bundles, skill-overlays, skill overlay, --allow, credential and ge push, and read each hit: none describes those routes' parameters or a credential check. Not re-read otherwise."
  - by: "claude/benchmark-all-runs"
    at: "2026-10-11T12:00:00Z"
    details: "Attestation only (custom benchmark runs filter, 2026-10-11): list_runs and the runs router gained a custom_benchmark filter and runs-client.ts a customBenchmark key; classification, reward summaries and the purged-run rule are unchanged."
    method: "Read the list_runs paragraph (leaves out purged runs unless include_purged) against list_runs: the new condition is one more WHERE ANDed with the existing ones and does not touch the purged_at condition."
    status: pass
  - by: "claude/benchmark-run-scores"
    at: "2026-10-11T12:00:00Z"
    details: "Private rounds (2026-10-11): a paragraph in the community leaderboard section says the round computation takes a RoundScope, with community_scope and private_group_scope, an ungraded mode for errored trials, and shared round_score_columns."
    method: "Read the new paragraph against dataset_leaderboard.py and custom_benchmark_run_scores.py after the refactor; the leaderboard and round-registry tests stayed green. The rest of the note was not re-read."
    status: pass
  - by: "claude/timeout-scores-zero"
    at: "2026-10-11T02:30:00Z"
    details: "Timeout scores zero (2026-10-10): the outcome table adds the ungraded agent timeout row (verifier started, no root or step reward) and a paragraph says such a trial scores 0, which checks still fail it, how the worker promotes its job, and that the backfill covers older rows."
    method: "Timeout scores zero (2026-10-10): read the new row and paragraph against ungraded_agent_timeout and timeout_zero_view in attempt_outcome.py, ingest_trial_result in results.py, _promote_graded_timeouts in ge_worker/service.py and _backfill_graded_timeouts, and their tests."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:58:34Z"
    details: "ge-analyze (Codex, PR 814): a jobs read also requires harbor_run jobs; only the finished-status rule is upload-only."
    method: "ge-analyze: read the jobs-target sentence against resolve_target and test_a_non_run_job_is_never_an_analysis_target; the rest was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:58:20Z"
    details: "ge-analyze (Codex, PR 814): POST /analyses refuses a revision on a run group or jobs target with 422."
    method: "ge-analyze (2026-10-11): read the refusal sentence against publish_analysis in routers/analyses.py and test_a_revision_names_only_a_round; the rest was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:58:20Z"
    details: "ge-analyze review (2026-10-10): a jobs target names finished harbor_run jobs only; a queued or non-run job is refused like another user's."
    method: "ge-analyze review (2026-10-10): read the sentence against resolve_target in services/analyses.py and test_a_jobs_target_must_be_finished_runs; the rest was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    details: "ge-analyze targets (2026-10-10): the analyses section names the renamed `analyses` table, the run-group and jobs targets, their read rule and the `/analyses` routes, keeping `/round-analyses` for reads."
    method: "ge-analyze targets (2026-10-10): read the analyses section against routers/analyses.py, services/analyses.py, the migration e4b7c2a91d35 and tests/test_analyses_api.py; the rest of the note was not re-read."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Attestation only: openapi.json gained the /orgs routes; run outcome schemas and routes are unchanged, and this note mentions no org or task-identity rule."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T01:30:00Z"
    details: "Regrade route, symlinks, messages (2026-10-10): the round-completion paragraph says the launched line counts re-runs and accepted regrades, or says nothing launched. Earlier: Regrade refusal text (2026-10-10): the round-completion paragraph now says how each regrade refusal is named: the API's detail text, a validation refusal's messages, or the HTTP status when the response carries neither. Earlier: Attestation only (repo sources, 2026-10-10): services/api/openapi.json adds the /repo-sources routes and their schemas; settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Pin move 056edc7f (2026-10-09): a new paragraph says a reward error's text is rewardkit's, that since harbor-patches#27 a failed Claude CLI judge reports its envelope's result, and that a trial shows it only once its task's verifier image carries that rewardkit. Earlier: Skill overlay runs (2026-10-08): added the section on the skill_overlay agent_options label, what evaluation_config reads, which skills entries stay unresolved, and the round-completion replay. Earlier: Merge of main (#784) into round analyses (2026-10-08): both sides' stamps kept; the merge changed no note text except the schema-head sentence where named. Main: Rounds keyed by the model (2026-10-08): review fixes add the sweep's one-day re-key, the public judge merge across routes and the regrade evidence rule; the leaderboard section now says a round is keyed on its model details only (round_identity_digest leaves out the judge), names migration a7d2c9e4b1f3 and its collision rule, lists each round's judges with counts, and describes the completion confirm's locked model, re-run/regrade tasks, judge override and regrades; the ingest paragraph says the digest covers every key but judge. Earlier: Round analyses (2026-10-08): a new paragraph describes publishing, listing and reading a round's analyses, the round_analyses table, latest_analysis_id on leaderboard rows and the analysis page. Earlier: Completed round ids (2026-10-08): the leaderboard rows now carry round_id and the table keys on it; a new paragraph describes the round-registry sweep, the completed_rounds table, revisions, incomplete_since, and GET /rounds/{round_id}, which refuses a visitor. Earlier: Merge with main (2026-10-07): no text change beyond main's own; both histories kept. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: PR 773 review round 2 (2026-10-07): the published digest also covers the run's environment. Earlier: Regrade button (2026-10-07): the batch_job_failed sentence names both operator actions, Retry failed and Regrade. Earlier: Run-group retry panel (2026-10-07): the batch_job_failed sentence says an operator retry reruns the agent, and the cohort paragraph states that a finished group with a failed run is in no cohort and how the runs table shows it. Earlier: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Compaction switch (2026-10-07): a self-hosted run's model_parameters may now hold compact_at. Earlier: Self-hosted reasoning (2026-10-06): replaced the sentence that a self-hosted run still records provider_default with the rule for the literal reasoning_effort, where the view takes it from, and which runs still record provider_default. Earlier: Self-hosted names (2026-10-06): replaced the never-resolves paragraph with three: a self-hosted run records a configuration (identity, model_parameters, digests), how a run stored under its alias is back-filled, and what RunRead and the table show. Earlier: Viewer time zone (2026-10-06): one paragraph added on which views show dates in the viewer's zone and the formatter that renders them. Earlier: Docker-lane verifier files (2026-10-06): replaced the ingest-is-unchanged sentence with the paragraph on the two cases; read against evidence._rotated_before_grading, results._reads_verifier_files, the reader in _read_trial_results and the ingest guard in ingest_trial_result. Earlier: Round completion spend limit (2026-10-06): the confirm gains a spend limit per task on gateway rounds. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Purge wording follow-up (2026-10-06): read only the adjacent admin-purge and owner-deletion paragraphs against run_purge.PURGEABLE_STATUSES, _has_graded_trial_clause and confirmed owner deletion. The unchanged rewards and ungraded failed/cancelled eligibility are limited to admin bulk purge; owner deletion removes successful-run rewards and criteria. Documentation-only correction; no full architecture audit. Earlier: Owner deletion (2026-10-06): read only the deletion paragraph against owned_run_deletion eligibility and seven new retention checks; retained regrades and published canonical scores are protected. Earlier: Own-key routes (2026-10-05): the canonical-model bullet no longer describes a transient alias that ingest replaces; the job carries the canonical model and ingest sets the route's canonical name and provider. Earlier: Self-hosted sampling (2026-10-04): RunRead carries model_sampling from the frozen route and the completed-runs view shows it under the model. Earlier: Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form. Earlier: Merge with main (2026-10-07): main's run-group Regrade button (#769) and this branch's Studio load settings both changed this note; both texts are kept. From main: Regrade button (2026-10-07): the batch_job_failed sentence names both operator actions, Retry failed and Regrade. Earlier: Merge with main (2026-10-07): main's run-group retry change (#767) and this branch's Studio load settings both changed this note; both texts are kept. From main: Run-group retry panel (2026-10-07): the batch_job_failed sentence says an operator retry reruns the agent, and the cohort paragraph states that a finished group with a failed run is in no cohort and how the runs table shows it. Earlier: Merge with main (2026-10-07): main's Hugging Face compute credential (#763) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compaction switch (2026-10-07): a self-hosted run's model_parameters may now hold compact_at. Earlier: PR 762 review round 2 (2026-10-07): RunRead gives the argument text to the submitter or an admin (viewer_owns), where the sentence had named the submitter alone. Earlier: Review fix (2026-10-07): added that every configuration read and a run's evaluation_configurations carry extra arguments as a fingerprint, over which the public digest is taken, and that RunRead gives the text to the submitter only. Earlier: Studio load settings (2026-10-07): added the model_load_settings configuration key (which two settings it holds, when it is absent, the shared projection for write time and backfill, the leaderboard readers that name it) and that RunRead and JobRead carry model_load_settings and model_parallel_slots, shown by runSamplingLabel; listed evaluation_config_lineage.py and dataset_leaderboard.py as sources. From main: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's graded-timeout text. From main: Merge of main (2026-10-07): main's PR 773 entries and this branch's grader-details entries are both kept, and the body holds both texts. Earlier: Merge with main (2026-10-07): retained both branches' scoped verification histories; the note body merged without conflicts. Earlier: PR 773 review round 2 (2026-10-07): the published digest also covers the run's environment. Earlier: PR 773 review round 1 (2026-10-07): the incomplete round's published digest is over exactly the fields it publishes. Earlier: Incomplete-round digest (2026-10-07): an incomplete round whose document holds Studio load settings shows a digest over its redacted document; the persisted one stays on the server for round completion. Earlier: Timeout step and repair-lock review (2026-10-07): scoped timeout passages read against shared root/step reward collection and submission-first repair locking; grade, deadlock and stale-row regressions failed before fixes and pass afterward. No full architecture audit. Earlier: Merge with main (2026-10-07): retained both branches' scoped verification histories; the note body merged without conflicts. Earlier: Timeout completion review (2026-10-07): completion requires parseable time and a primary reward; positive job-wide gateway counts cannot rescue zero agent usage, and corrected jobs can be reconsidered on a bounded rerun. Earlier: Timeout review guards (2026-10-07): refused evidence does not clear timeout errors; completed step usage participates in model-call checks, and repairs stay inside the advertised outcome page. Earlier: Graded agent timeouts (2026-10-07): completed grading clears the effective timeout error while retaining earned rewards and raw Harbor evidence; model-free attempts, missing evidence, grading errors and cancellation remain excluded. Earlier: Merge with main (2026-10-07): main's run-group Regrade button (#769) and this branch's Studio load settings both changed this note; both texts are kept. From main: Regrade button (2026-10-07): the batch_job_failed sentence names both operator actions, Retry failed and Regrade. Earlier: Merge with main (2026-10-07): main's run-group retry change (#767) and this branch's Studio load settings both changed this note; both texts are kept. From main: Run-group retry panel (2026-10-07): the batch_job_failed sentence says an operator retry reruns the agent, and the cohort paragraph states that a finished group with a failed run is in no cohort and how the runs table shows it. Earlier: Merge with main (2026-10-07): main's Hugging Face compute credential (#763) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compaction switch (2026-10-07): a self-hosted run's model_parameters may now hold compact_at. Earlier: PR 762 review round 2 (2026-10-07): RunRead gives the argument text to the submitter or an admin (viewer_owns), where the sentence had named the submitter alone. Earlier: Review fix (2026-10-07): added that every configuration read and a run's evaluation_configurations carry extra arguments as a fingerprint, over which the public digest is taken, and that RunRead gives the text to the submitter only. Earlier: Studio load settings (2026-10-07): added the model_load_settings configuration key (which two settings it holds, when it is absent, the shared projection for write time and backfill, the leaderboard readers that name it) and that RunRead and JobRead carry model_load_settings and model_parallel_slots, shown by runSamplingLabel; listed evaluation_config_lineage.py and dataset_leaderboard.py as sources. Earlier: Self-hosted reasoning (2026-10-06): replaced the sentence that a self-hosted run still records provider_default with the rule for the literal reasoning_effort, where the view takes it from, and which runs still record provider_default. Earlier: Self-hosted names (2026-10-06): replaced the never-resolves paragraph with three: a self-hosted run records a configuration (identity, model_parameters, digests), how a run stored under its alias is back-filled, and what RunRead and the table show. Earlier: Viewer time zone (2026-10-06): one paragraph added on which views show dates in the viewer's zone and the formatter that renders them. Earlier: Docker-lane verifier files (2026-10-06): replaced the ingest-is-unchanged sentence with the paragraph on the two cases; read against evidence._rotated_before_grading, results._reads_verifier_files, the reader in _read_trial_results and the ingest guard in ingest_trial_result. Earlier: Round completion spend limit (2026-10-06): the confirm gains a spend limit per task on gateway rounds. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Purge wording follow-up (2026-10-06): read only the adjacent admin-purge and owner-deletion paragraphs against run_purge.PURGEABLE_STATUSES, _has_graded_trial_clause and confirmed owner deletion. The unchanged rewards and ungraded failed/cancelled eligibility are limited to admin bulk purge; owner deletion removes successful-run rewards and criteria. Documentation-only correction; no full architecture audit. Earlier: Owner deletion (2026-10-06): read only the deletion paragraph against owned_run_deletion eligibility and seven new retention checks; retained regrades and published canonical scores are protected. Earlier: Own-key routes (2026-10-05): the canonical-model bullet no longer describes a transient alias that ingest replaces; the job carries the canonical model and ingest sets the route's canonical name and provider. Earlier: Self-hosted sampling (2026-10-04): RunRead carries model_sampling from the frozen route and the completed-runs view shows it under the model."
    method: "Regrade route, symlinks, messages (2026-10-10): read that sentence against launchedText in web/src/app/(app)/benchmarks/benchmarks-index.tsx and its three tests. The rest of the note was not re-read. Earlier: Regrade refusal text (2026-10-10): read that sentence against retryTrialGrading in web/src/data/trial-stream.ts and requestErrorDetail in web/src/data/client.ts; the two new trial-stream tests fail on the old fallback and pass after. The rest of the note was not re-read. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Pin move 056edc7f (2026-10-09): read the paragraph against rewardkit's ClaudeCodeBackend._error_result at 056edc7f, results.py's reward-error ingest (error text stored as given) and images/verifier/Dockerfile's rewardkit wheel install. The rest of the note was not re-read. Earlier: Skill overlay runs (2026-10-08): read the new section against evaluation_config._skill_overlay and _safe_options, bundle.materialised_skill_parts and round_completion._replayed_launch; test_skill_overlay_launch.py's identity and replay tests and test_evaluation_config.py pass. The rest of the note was not re-read. Earlier: Merge of main (#784) into round analyses (2026-10-08): checked the merged note holds both sides' sentences unchanged. Main: Rounds keyed by the model (2026-10-08): read the review-fix sentences against completed_rounds._rekey_recent_trials, dataset_leaderboard._public_judges and round_completion._regradable (grading_evidence_refusal, current task digest); read those paragraphs against evaluation_config.round_identity_digest and GRADING_KEYS, dataset_leaderboard (judge beside config, round_judges CTE, _public_configuration and _progress_configuration), the migration, round_completion._regradable and the route's _judge_override, and benchmarks-index.tsx CompleteRoundAction. The rest of the note was not re-read. Earlier: PR 783 review round 2 (2026-10-08): read the UTF-8, manifest-size, frozen-revision and 500-row sentences against store_round_analysis, routers/rounds.publish_round_analysis and ResultsTable; test_a_report_the_page_cannot_open_is_refused_at_publish, test_a_default_revision_is_the_one_before_the_upload_streamed and the page test for paging fail before and pass after. PR 783 review (2026-10-08): read the member-count, per-file cap and page sentences against bundle_stream._consume (members counter), round_analyses.store_round_analysis (MAX_FILE_BYTES) and routers/rounds.list_analyses (limit); test_repeated_member_names_count_toward_the_entry_cap, test_a_report_file_too_large_to_read_is_refused_at_publish and test_a_round_lists_a_bounded_page_of_analyses fail before and pass after. Round analyses (2026-10-08): read the new analyses paragraph against routers/rounds.py (publish, list, detail, file routes, CurrentUser), services/round_analyses.py, bundle_stream entry_file, task_tree read_manifest/read_manifest_file, the round_analyses table and migration d7a3f19c2e40, dataset_leaderboard latest_analysis_id, main._apply_private_cache_boundary (/round-analyses/), and the web page under benchmarks/analyses; the four round_analysis tests in test_dataset_reads_api.py and the page tests pass. PR 782 review (2026-10-08): read the lock and cache sentences against _register_dataset (pg_advisory_xact_lock before eligible_round_trials) and main._apply_private_cache_boundary (/rounds/); test_a_dataset_is_locked_before_its_rounds_are_read and the header assertions in test_a_round_reads_its_members_by_id fail before and pass after. Completed round ids review (2026-10-08): read the purged-member and failing-dataset sentences against round_members (purged_at) and register_completed_rounds (per-dataset try, aggregate raise); test_a_round_leaves_out_a_purged_member and test_one_datasets_failure_does_not_stop_the_others fail before and pass after. Completed round ids (2026-10-08): also read the member-visibility and per-dataset commit sentences against round_members (job_visible_to) and register_completed_rounds; test_a_round_lists_only_members_the_caller_can_see and test_one_datasets_failure_keeps_the_others_rounds fail without their fixes and pass with them. Read the changed sentence and the new paragraph against dataset_leaderboard.eligible_round_trials, services/completed_rounds.py (register_completed_rounds, _apply, round_members), routers/rounds.py (CurrentUser), schedules.py (round-registry, 5 minutes), the completed_rounds table and migration c4e1d8a2f6b9, and web dataset-client.ts and benchmarks-index.tsx; the four round tests in test_dataset_reads_api.py fail on main and pass here. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): only the stamps conflicted, with main's graded-timeout and trial-page changes; both branches' verification histories are kept in this stamp and the note bodies merged without conflict. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: PR 773 review round 2 (2026-10-07): read the sentence against dataset_leaderboard._progress_configuration. Earlier: Regrade button (2026-10-07): read that sentence against _create_run_group_attempt_replacement; the rest of the note was not re-read. Earlier: Run-group retry panel (2026-10-07): read those two passages against _create_run_group_attempt_replacement, read_run_group_cohort, fetchRunGroupCohort and run-groups-table.tsx; the rest of the note was not re-read. Earlier: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Earlier: Compaction switch (2026-10-07): added compact_at to the self-hosted model_parameters sentence and read it against evaluation_config_lineage._parameters and evaluation_config; the rest of the body was not re-read. Earlier: Self-hosted reasoning (2026-10-06): read that paragraph against evaluation_config.evaluation_config and completed-runs-table.tsx (effortLabel, runSamplingLabel) and their tests; the rest of the note was not re-read. Earlier: Self-hosted names (2026-10-06): read those paragraphs against evaluation_config.py, evaluation_config_lineage.py, evaluation_config_backfill.py, run_groups._frozen_build, runs.py and completed-runs-table.tsx; the pure function was run on the six alias-stored trials in the shared database (.notes/scratch/2026-10-06-sh-comparable/project_old_trials.py). The rest of the note was not re-read. Earlier: Viewer time zone (2026-10-06): read only the new paragraph against completed-runs-table.tsx, runs-table.tsx, runs-activity.tsx, benchmarks-index.tsx and lib/utils.ts; seen in a browser on the worktree's web server (Date ran 2026-10-06 13:44 EDT). The rest of the note was not re-read. Earlier: Docker-lane verifier files (2026-10-06): read only that paragraph against results.py; test_a_docker_lane_zero_the_judge_never_scored_is_labelled_no_answer (rotated, shared, neither, judged) fails on main for the rotated, shared and judged cases and passes here; the five unlabelled zeros are a read-only count of the shared database on 2026-10-06. Earlier: Round completion spend limit (2026-10-06): read the sentence on the Complete this round confirm against benchmarks-index.tsx's CompleteRoundAction and added its spend box; the rest of the note was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Purge wording follow-up (2026-10-06): read only the adjacent admin-purge and owner-deletion paragraphs against run_purge.PURGEABLE_STATUSES, _has_graded_trial_clause and confirmed owner deletion. The unchanged rewards and ungraded failed/cancelled eligibility are limited to admin bulk purge; owner deletion removes successful-run rewards and criteria. Documentation-only correction; no full architecture audit. Earlier: Owner deletion (2026-10-06): read only the deletion paragraph against owned_run_deletion eligibility and seven new retention checks; retained regrades and published canonical scores are protected. Earlier: Own-key routes (2026-10-05): read the bullet against ingest_job_result (the transient_model_alias parameter and _canonicalize_model_alias are removed), the canonical overwrite in _ingest_trial and the worker's _byok_model_identity; test_cheaperinference_admission_freezes_user_route_without_key and the DeepSeek ingest test pass with Harbor reporting the canonical model. Earlier: Self-hosted sampling (2026-10-04): read against services/runs.py _self_hosted_models_by_job and run_summaries, web data/runs-client.ts and benchmarks/completed-runs-table.tsx runSamplingLabel; data/hooks.ts gained only the endpoints.setSampling action, which this note does not describe. Earlier: Docker-lane image pins (2026-10-03): the evaluation-configuration paragraph read against evaluation_config._safe_environment and _pinned_kwargs: the pinned import with exactly one frozen_images map of pinned digests projects as type docker, source_build false; any other shape leaves the config null. Earlier: OKF sweep (2026-10-02): read the verifier-details, attempts-axis, void and trial-artifacts passages against services/api/src/ge_api/services/results.py, run_groups.py, schemas.py, cli.py, cli_run_artifact_storage.py and packages/ge-core/src/ge_core/harbor/attempt_outcome.py. Earlier: #654 third review (2026-10-03): the outcome command builds its resolver only with --include-score-reasons; read against cli._run_attempt_outcome_backfill. Earlier: Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Regrade button (2026-10-07): read that sentence against _create_run_group_attempt_replacement; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Run-group retry panel (2026-10-07): read those two passages against _create_run_group_attempt_replacement, read_run_group_cohort, fetchRunGroupCohort and run-groups-table.tsx; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compaction switch (2026-10-07): added compact_at to the self-hosted model_parameters sentence and read it against evaluation_config_lineage._parameters and evaluation_config; the rest of the body was not re-read. Earlier: PR 762 review round 2 (2026-10-07): read the sentence against runs.viewer_owns and runs.run_read. Earlier: Review fix (2026-10-07): read those sentences against dataset_leaderboard.py, runs.py (run_read and the configuration projection) and their tests. Earlier: Studio load settings (2026-10-07): read the two new paragraphs against evaluation_config.py, evaluation_config_lineage.py (_parameters, _PARAMETER_COLUMNS), dataset_leaderboard.py (_CONFIGURATION_KEYS and the two projections), run_groups._frozen_build, runs.py, schemas.py and completed-runs-table.tsx with their tests. The rest of the note was not re-read. From main: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Merge of main (2026-10-07): restored this branch's two entries the earlier merge stamp dropped (Gitar on PR 772); the verifier-details section still matches verifier_details._score_map and reward_details._bounded; the rest of the body was not re-read. Earlier: Compared the three frontmatter versions and preserved each branch's additions. The note body was not re-verified. Earlier: PR 773 review round 2 (2026-10-07): read the sentence against dataset_leaderboard._progress_configuration. Earlier: PR 773 review round 1 (2026-10-07): read the sentence against dataset_leaderboard._progress_configuration. Earlier: Incomplete-round digest (2026-10-07): read the incomplete-progress paragraph and the load-settings paragraph against dataset_leaderboard._progress_configuration and round_completion.round_completion. Earlier: Compared the three frontmatter versions and preserved each branch's additions. The note body was not re-verified. Earlier: Timeout completion review (2026-10-07): read only changed outcome, gateway evidence and repair passages against graded_agent_timeout, classify_agent_phase and attempt_outcome_backfill; completion, gateway scope and rerun regressions failed before and passed after. The 362-case focused suite passed. No whole-note or deployment verification. Earlier: Timeout review guards (2026-10-07): read only the changed outcome and repair passages against timeout_grade_evidence, classify_agent_phase, results.ingest_trial_result and attempt_outcome_backfill; evidence, step usage and pagination regressions failed before their fixes. The combined 417-case focused suite passed. No whole-note or deployment verification. Earlier: Read the changed outcome and repair passages against graded_agent_timeout, classify_agent_phase, results.ingest_trial_result, CLI completed-grade validation, completed_graded_run and attempt_outcome_backfill; verified task and group state in the browser after historical repair. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Regrade button (2026-10-07): read that sentence against _create_run_group_attempt_replacement; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Run-group retry panel (2026-10-07): read those two passages against _create_run_group_attempt_replacement, read_run_group_cohort, fetchRunGroupCohort and run-groups-table.tsx; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compaction switch (2026-10-07): added compact_at to the self-hosted model_parameters sentence and read it against evaluation_config_lineage._parameters and evaluation_config; the rest of the body was not re-read. Earlier: PR 762 review round 2 (2026-10-07): read the sentence against runs.viewer_owns and runs.run_read. Earlier: Review fix (2026-10-07): read those sentences against dataset_leaderboard.py, runs.py (run_read and the configuration projection) and their tests. Earlier: Studio load settings (2026-10-07): read the two new paragraphs against evaluation_config.py, evaluation_config_lineage.py (_parameters, _PARAMETER_COLUMNS), dataset_leaderboard.py (_CONFIGURATION_KEYS and the two projections), run_groups._frozen_build, runs.py, schemas.py and completed-runs-table.tsx with their tests. The rest of the note was not re-read. Earlier: Self-hosted reasoning (2026-10-06): read that paragraph against evaluation_config.evaluation_config and completed-runs-table.tsx (effortLabel, runSamplingLabel) and their tests; the rest of the note was not re-read. Earlier: Self-hosted names (2026-10-06): read those paragraphs against evaluation_config.py, evaluation_config_lineage.py, evaluation_config_backfill.py, run_groups._frozen_build, runs.py and completed-runs-table.tsx; the pure function was run on the six alias-stored trials in the shared database (.notes/scratch/2026-10-06-sh-comparable/project_old_trials.py). The rest of the note was not re-read. Earlier: Viewer time zone (2026-10-06): read only the new paragraph against completed-runs-table.tsx, runs-table.tsx, runs-activity.tsx, benchmarks-index.tsx and lib/utils.ts; seen in a browser on the worktree's web server (Date ran 2026-10-06 13:44 EDT). The rest of the note was not re-read. Earlier: Docker-lane verifier files (2026-10-06): read only that paragraph against results.py; test_a_docker_lane_zero_the_judge_never_scored_is_labelled_no_answer (rotated, shared, neither, judged) fails on main for the rotated, shared and judged cases and passes here; the five unlabelled zeros are a read-only count of the shared database on 2026-10-06. Earlier: Round completion spend limit (2026-10-06): read the sentence on the Complete this round confirm against benchmarks-index.tsx's CompleteRoundAction and added its spend box; the rest of the note was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Purge wording follow-up (2026-10-06): read only the adjacent admin-purge and owner-deletion paragraphs against run_purge.PURGEABLE_STATUSES, _has_graded_trial_clause and confirmed owner deletion. The unchanged rewards and ungraded failed/cancelled eligibility are limited to admin bulk purge; owner deletion removes successful-run rewards and criteria. Documentation-only correction; no full architecture audit. Earlier: Owner deletion (2026-10-06): read only the deletion paragraph against owned_run_deletion eligibility and seven new retention checks; retained regrades and published canonical scores are protected. Earlier: Own-key routes (2026-10-05): read the bullet against ingest_job_result (the transient_model_alias parameter and _canonicalize_model_alias are removed), the canonical overwrite in _ingest_trial and the worker's _byok_model_identity; test_cheaperinference_admission_freezes_user_route_without_key and the DeepSeek ingest test pass with Harbor reporting the canonical model. Earlier: Self-hosted sampling (2026-10-04): read against services/runs.py _self_hosted_models_by_job and run_summaries, web data/runs-client.ts and benchmarks/completed-runs-table.tsx runSamplingLabel; data/hooks.ts gained only the endpoints.setSampling action, which this note does not describe. Earlier: Docker-lane image pins (2026-10-03): the evaluation-configuration paragraph read against evaluation_config._safe_environment and _pinned_kwargs: the pinned import with exactly one frozen_images map of pinned digests projects as type docker, source_build false; any other shape leaves the config null. Earlier: OKF sweep (2026-10-02): read the verifier-details, attempts-axis, void and trial-artifacts passages against services/api/src/ge_api/services/results.py, run_groups.py, schemas.py, cli.py, cli_run_artifact_storage.py and packages/ge-core/src/ge_core/harbor/attempt_outcome.py. Earlier: #654 third review (2026-10-03): the outcome command builds its resolver only with --include-score-reasons; read against cli._run_attempt_outcome_backfill."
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
  - "web/src/components/benchmark-leaderboard.tsx"
  - "web/src/data/trial-stream.ts"
  - "web/src/app/(app)/runs/runs-activity.tsx"
  - "web/src/app/(app)/runs/runs-lists.tsx"
  - "web/src/app/(app)/runs/runs-table.tsx"
  - "web/src/app/(app)/runs/stage-tone.ts"
  - "web/src/app/(app)/runs/run-link.ts"
  - "web/src/app/(app)/runs/run-navigation.tsx"
  - "web/src/app/(app)/tasks/[[]id]/workbench.tsx"
---

# Run Outcome Classification

## Trial analysis credentials

Analysis readiness treats a CLI proxy as a native credential. It prefers the original usable credential. The
selected login still has to list the model when the analysis launches.

## Result presentation

The general and active run lists apply visibility and filters before selecting
page IDs. Benchmark membership and displayed rewards are loaded only for those
IDs. Membership is one index probe per distinct page task (`_membership`, a lateral
join, shared with the by-task graded-runs read), so its cost does not follow the size
of `tasks`. Reward sorting still ranks all matching runs before pagination; counts use
the same filters and task join as page selection.

Across local Docker and cloud execution lanes, the verifier panel treats a recorded scalar reward (including zero) as a scored result without requiring per-criterion details or a task validity gate. No-answer and void outcomes retain their distinct labels; absent results are not described as completed grades. The validity gate is presented separately from the trial score. A void trial (no scored reward, and an exception or a recorded attempt failure) shows the exception type, or the failure's code where the trial names no exception, then `failureReason`. That is the attempt failure's message when the trial read carries it, else the `failure-reasons.ts` sentence for its code, else nothing. `trial_projection.trial_read` keeps the message for the submitter, and for an admin unless the trial is owner-only. The panel claims nothing about a reward file, because it reads no record of one. A scored trial whose launch declared `execution_integrity` is the one relabel: the panel heads it "Execution integrity" with passed or failed, and runs lists show its saved human preference in the reward cell, or "Integrity passed" or "Integrity failed" when no review round can show the run ([Repository-declared human preference](repository-human-review.md)).

The verifier reads the trial's rewards as `GET /trials/{id}/rewards?include_declared_grading_type=true`, which wraps the same rows with `declared_grading_type`: the API reads the task's bounded `task.toml` only when the viewer may read that task, takes a simple `[metadata].grading_type` identifier by the grammar the browser reader used, and returns null for a withheld task, a trial with no task, no `task.toml` or an unsupported declaration; an unreadable store is null with one warning naming only the error class, and never fails the rewards. Without the flag the route still returns the plain array, and an older server's array leaves the label unset without another read. A trial whose authorized detail already names a different regrade reads its own rewards without the flag and takes the label from that regrade; only when that regrade yields no grading does it read its own rewards once more with the flag, for a trial with a task. The browser makes no `GET /tasks/{id}/file` request for the label, and labels `automated`, `llm_judge`, and `hybrid` accordingly. This is the task's declared method, not proof of which checks ran; missing, unsupported, or unreadable metadata leaves the score visible without an inferred method. Other simple identifiers are displayed with underscores replaced by spaces. Scalar-only results are described neutrally because automated checks, LLM judges, and hybrid verifiers may report them.

The runs table labels another user's linked trial as shared. An unlinked activity row says no trial is available from that row; ownership alone no longer produces a claim that a trajectory is unreadable. Trial and task authorization, owner-only execution logs, and private-task visibility remain enforced by the existing APIs.

Run-group concurrency copy omits the subscription-setting parenthetical.

Every benchmark Runs tab, dataset and custom, opens with Only
mine checked, on every lane (`RunsLists`, issue 1830, 2026-11-14). The in-progress strip
and the individual runs table then both send `submitted_by` with the viewer's id, so each
shows only the viewer's own runs. Clearing the box widens both to every run
`job_visible_to` admits. Either change drops the page held from the other setting, on
the replica and REST lanes alike (`sameSubmitter`, `heldForSubmitter`), so a list
shows loading until the new read returns (REST shows at once a page its query cache still holds for that setting, then refetches
it once it is over 30 seconds old, `staleTime` in `providers.tsx`), never the other setting's rows; a change of
search, sort, status or page still holds the page. Since STA-700 the site-wide Runs page is removed. STA-955 makes individual Runs and In progress
workbench controls check access on selection in both REST and Zero, on every execution lane.
A job control reads opted-in job detail once and uses that job's exact authorized task.
Its own task and Execution logs controls require the displayed task to match, and Execution logs stays submitter-only.
Agent retry checks the predecessor job for the submitter or an admin. Other readers check only the displayed task
and see the predecessor id as text. A replacement checks its own job and task. Rows without a known task
show the predecessor or replacement job id as text.
An unavailable candidate is reported in place, and a failed recheck of a run group or its execution lineage shows that message once. Hover starts no workspace read.
A newer selection, including a trial link, supersedes a pending check. A viewer, generation, scope or displayed
window change discards its response. Trial links and their evidence retain their own authorization.
The grading retry control reads the replacement job by id even when terminal to
link its actual task version; its live subscription stays active-only. A
benchmark's run groups table is not filtered by it, and
`GET /runs` and `GET /runs/active` without `submitted_by` still return every visible run.

Public/custom benchmark Runs tabs share four-item scroll viewports for
individual runs and in-progress benchmark, task and run lists. Each archive run includes
its diagnostic row in its measured height, and each run group its panel row, both through
`heightWithDetailRows` in `four-row-scroll.tsx`; headers stay visible and page controls remain
outside the viewport. Page and filter changes start at the top. Void/failed trial links in
child-job and execution-lineage details use the same four-item limit, retaining every link.
In the Runs table, the in-progress lists and the graded runs table's Task column, a task whose org is an
account's user id reads as that person's saved name with the raw `org/name` on hover
(`runTaskLabel`, `TaskLabel`; `okf/architectures/ui-lab-consoles.md`); in-progress groups still key and
name their scroll regions by the raw `org/name`.
Main task/catalog lists and Analyze views keep their existing behavior.

Harbor reports a job as succeeded when its pipeline ran. That is not the same
as "the agent answered and the grader judged it". Ticket 166 introduced one
classification, decided once at ingest and read everywhere else, so the run
list, the run-group panel, the trial page and the persisted rows all agree.

The task workbench has Transcript, Grades, Logs, and Outputs tabs. It selects
Logs when either the job failed or the transcript reports an error, showing
retained stdout/stderr or its availability explanation without needing an agent
trajectory. A failed run of a task that names a log opens on that log instead when the log has a line
(2026-12-25, STA-1624, [ADR-0097](../adrs/adr-0097-a-task-names-its-live-log.md)). A failure that arrives while the page is open moves the reader there from
every tab but a `Live log` that has a line, whose reader keeps the log and the place
(`reopenKey` and `staysOpen` of `ModuleHost`, 2026-12-25). Outputs lists the declared files and archive members the agent's
run left behind, marks one it cannot serve `no download here` and previews Markdown inline — the trial page's own component
(`TrialOutputs`), shared rather than duplicated, so a workbench reader sees the
same collected answer a reviewer sees on the trial page. Readers mount only
while their tab is selected. For a team run, Transcript has a button for each agent and reads only the
chosen one's transcript ([UI Lab and Workbench Console Architecture](ui-lab-consoles.md)). The private folder applies the selected trial's
authorization independently of the retained artifact listing, as described in
[UI Lab and Workbench Console Architecture](ui-lab-consoles.md). A
grading-retry control sits in the run toolbar beside the agent and model
chips, offering "Retry grading" when the server marks the trial's grading
failure retryable and naming why not otherwise. The control reads the trial with its regrade
fields, which is slow for the run's submitter, so the page draws it only once its own trial read
has answered or failed, and, on a finished team run where neither the job nor the trial failed,
once the agents' transcript list has answered or failed too (2026-12-25, STA-1602; every lane). A failed
team run that opens on its log waits for that list as well, since the list names the log (STA-1624).
Its lane picker has Recheck readiness to refresh the available lanes before retrying.
Both grading actions keep an explicit lane choice and block submission if its
readiness is unknown or the lane is unavailable without a preparation path.
The saved workbench opens Change judge in a scrollable panel bounded by the viewport.
A grading retry refusal appears in that panel while it is open and in the run toolbar
after it closes.

A trial whose agent phase left no output shows, in place of that reason,
**Use latest version** for that trial's task alone when `GET /trials/{id}`
returns `latest_version_rerun`. The offer uses the same group eligibility and
newer-version selection as the Runs list's button (`newer_version_task_ids`),
matched to the trial's task family, and the press sends `scope:
"newer_versions"` with that one newer task id, so it starts one task, never the
group. When no offer applies (no group, a Library or compared run, an
ineligible or already-held version, or a viewer who cannot rerun), the control
keeps the reason text, "grading retry unavailable", with the server's wording.

The published task file preview is catalog inspection only. Reading a bundle
file creates no execution, trial evidence, grading event, or outcome projection.

## The classification (decided at ingest)

`ge_core.harbor.attempt_outcome` reads the trial document and its evidence:

| Outcome | Meaning | Where it shows |
| --- | --- | --- |
| scored | the verifier produced reward dimensions | reward rows `scored` |
| scored + `no_answer` | the verifier scored **0** without judging because the agent gave no output (every retained detail has an explicit numeric 0, an empty criteria list, and a string note saying "judge not invoked"); mixed graded/unjudged or incomplete details never classify the whole trial as `no_answer`. It counts as a scored 0 on every lane when the agent produced output tokens, read from the trial's token total or from any step's `agent_result` when one unmeasured step leaves that total NULL, or from the known output of a `team-harness` trial with no total (`answered_or_worked` in `trial_policy.py`), and stays uncounted with none, as a refusal before generation | `score_reason = no_answer`; "no answer" chip; the trial read's `no_answer_counts` (from `no_answer_counts` in `trial_policy.py`) turns the verifier panel's "Not graded" into "Scored 0 · no answer"; the flag applies only that output test, so whether a board counts the trial (an additional grading or a replaced grade does not) stays `counted_trial`'s |
| scored + `refusal` | the agent refused the task (Harbor's `agent_refused_task` rows: `AgentSafetyRefusalError`, `ContentPolicyViolationError`) and the primary `reward` is 0; since harbor-patches#99 Harbor records that 0 without running the verifier, a refused step ends a multi-step trial, and Claude Code's `model_refusal_fallback` event is the requested model's refusal, so the trial is filed under the model asked for. Ingest labels a refusal only at a 0 (`refusal_scored_zero` in `attempt_outcome.py`), so one an earlier pin graded above 0 gets no reason; either way a valid grade counts on every lane. A provider content-policy rejection proves a model call even when answered requests and usage are zero. An agent safety refusal with proven zero calls still fails | `score_reason = refusal`; "refusal" chip in the trial header; the verifier panel reads "Scored 0 · refusal"; run-group attempts carry `refusal_count` and the Analyze Trial outcomes card has a Scored, refusal segment |
| failed attempt (agent) | the agent phase finished without one model call (`agent_no_model_calls`), the VM raised before the run (`agent_environment_error`), an image could not be pulled (`environment_image_unavailable`), or the model provider ended the run with an error Harbor names transient (`TRANSIENT_AGENT_EXCEPTIONS` in `attempt_outcome.py`: `ApiInternalServerError`, `ApiOverloadedError`, `ApiConnectionClosedError` and `ApiResponseStalledError` record `provider_unavailable`, an automatic agent-stage row in the retry-policy registry, so the group's retry budget reruns them, a one-slot run that kept its failed trial included (`after_trial`, `run-submission.md`). This holds on the Batch lane, whose agent VM record is classified; the Docker lane classifies no agent record, so a mid-run agent error in a single-step Docker run stays a grader failure whatever its cause. Since issue 1863 that includes a `NonZeroAgentExitCodeError` beside a reward on every one-machine run (Docker, sandboxes graded in place, CLI imports without a split agent record): the trial keeps its exception and reads `void` (`outcome_class`), its job fails at the grader stage as `grader_exception`, which Harbor's row retries, and since the agent left its output the trial is `regradable_trial`, so the group offers Regrade beside Retry failed, whose rerun of the agent is the retry Harbor's row means. The split Batch lane stores the same exit as a retryable `agent_environment_error`; giving one-machine runs that classification is issue 1908. A multi-step Docker run's steps are classified (failed attempt (step), below), so a step's 5xx records `provider_unavailable` there too. `ApiRateLimitError` is left out because 65 of its 68 production failures in Oct-Nov 2026 were Antigravity quotas that reset hours later, and it, `UnknownApiError`, `ApiUsageLimitError` and every other exception stay `agent_environment_error`, which is not automatic; `test_every_pinned_api_error_is_classified_for_retry` fails a pin move that adds an unclassified Harbor API error). Whether the failure is retryable follows Harbor's error policy row for its exception (`retry_can_help` in `ge_core/harbor/error_policy.py`, issue 1863; SE kept its own lists before), so a non-zero exit is retryable and a time limit, a refusal, a bad request or an authentication error is not; an image pull stays not retryable, and SE's two task image exceptions keep their own rows. A trial whose artifact copy failed fails here as `artifact_collection_failed` (STA-170 P4, not retryable as-is, not automatic) when ingest finds all three: no reward; an agent that recorded output with no exception at the top or in any step; and a manifest that is missing, unreadable (a file that does not decode as UTF-8 text, such as one starting with a byte-order mark, or any row Harbor's own `ArtifactManifestEntry` refuses, such as one with no `type` or `status`, an unknown status, or a destination that is not a string), that has no row for the convention artifacts dir Harbor collects in every trial (`/logs/artifacts`, or `C:/logs/artifacts` on Windows), or whose latest row for a copy is `failed` (`regrade_policy.collection_lost`, read from a Batch regrade's agent-phase record and folder, else the trial's own; a grader trial whose agent phase cannot be found is not judged, and neither is a cancelled trial, by its cancellation receipt or Harbor's own `CancelledError` record (a cancelled packed grader phase reaches ingest as `batch_phase_not_succeeded`), whose cancellation is its outcome). `classify_collection_lost` runs after `classify_grader_refusal` and before `classify_grader_attestation`, so a verifier exception, a NOT SCORED line or a grader's own refusal keeps its cause. The rule holds on every lane. Harbor's regrade refuses such a record, and the stored failure keeps the trial out of `regradable_trial`, so the group's Retry failed reruns it and Regrade skips it. A CLI import with the same record is classified the same way. Rows stored before P4, such as trial 3a9217b9's, keep their stored code | `_ge_attempt_outcome = failed`; reward rows rewritten to `errored` / `agent_failed` |
| failed launch (task secret) | the task requires a registry variable such as `HF_TOKEN` and the submitter has no usable saved token, or a `start.sh` run names a saved login that is not the submitter's, was removed or revoked, or does not fit one `.env` line (`task_secret_missing`, not retried by the platform; fix the login in Settings and run it again); refused before any VM boots on the Docker and Batch lanes alike | job `failed`, `last_error` names the Settings entry, or the `.env` name the login was picked for |
| failed attempt (verifier) | the judge could not grade, the grader said in its details that its own run did not score though it wrote a reward (`classify_grader_refusal`, below) (`verifier_not_scored`, retryable as-is; `judge_credential_unusable` and `judge_model_unsupported`, not retryable as submitted: the credential or the model must change), or a multi-agent team trial's `sandbox-ledger.jsonl` (read from the agent phase folder on a Batch regrade, else the trial's own) records a failed pre-verifier checkout (`verify_checkout_failed`, `verifier_without_checkout`, or a failed `mark_graded` naming missing checkout, with no subsequent `verify_checkout` / `verify_checkout_late`; STA-571 PR 2b, principal-requested under Code 14), which fails the attempt as `verify_checkout_failed` (retryable as-is via operator Retry failed, not automatic, excluded from `regradable_trial` because team runs grade in place) rather than scoring a stale workdir's `0.0` across live ingest (`results.py`), admin grade admission (`cli_run_artifacts.py`), and CLI import (`cli_run_import.py`), leaving cancelled trials unjudged (`collect_team_checkout_failure` streams `sandbox-ledger.jsonl` line by line without a reader byte cap; Batch ingest also has no per-file read cap; if the file cannot be read, it returns `None` and the trial follows the ordinary path, which can leave a stale `0.0` scored). A run group's trial rerun skips a `verifier_not_scored` attempt whose agent output and run tree are kept; it is regraded from its trial page instead (`regradable_trial`, issue 1870) and stays an uncounted failed attempt until that regrade scores it | same, phase `verifier` |
| failed attempt (step) | a multi-step trial in which any step raised an exception other than a cancellation or one whose reward Harbor counts (an exhausted budget such as a timeout, or a refusal; `reward_counts`) beside the successful grade a graded agent error needs (the trial's primary `reward`, finite reward dimensions, and a reward-error sidecar of aggregate errors on scored dimensions only; `_successful_grade`, the same check `graded_agent_error` makes); a budget-exhausted step can also count under the rewardless zero rule below. A refusal needs Harbor's grade, and a judge's reward error still fails the attempt (`classify_step_failures`, which reads a split Batch run's agent-phase record as well as its grader's result; the backfill has only the stored result): the step's own agent or grader failure is named, its message prefixed `step <name>:`; a step grader image that did not build (`steps/<name>/tests:`) is phase `verifier`, and so is a Harbor grader-stage exception (`GRADER_EXCEPTION_TYPES` in `attempt_outcome.py`: `verifier_not_scored`, except Harbor's `RegradeError`, which is `source_evidence_invalid`); anything else is phase `agent`. Each step's failure is retryable as Harbor's error policy row for its exception says (`retry_can_help`). With several failed steps the attempt is phase `agent` if any step's agent failed, retryable only if every failed step is, and its message counts them. It takes an automatic registry reason only when every failed step, in either phase, has one: otherwise the first step in the phase whose reason is not automatic names it, and when only a grader step is manual the agent's reason falls back to `agent_environment_error`. So a 5xx in one step beside a rate limit, or beside a judge out of quota in a grader step, stays manual (`retries_automatically` in `retry_policy.py`, which also holds the phase-to-stage map the worker uses; 1 of 35 Oct-Nov 2026 trials with a 5xx step mixed it with a lasting or grader failure) | same as the failed attempt it maps to |
| graded agent error | Harbor recorded an agent error whose reward its error policy table counts (the rows of `ERROR_POLICIES` whose `has_valid_reward` is true, `reward_valid` before Harbor 0.28: an exhausted budget such as `AgentTimeoutError` or a context or output limit, or a refusal such as `AgentSafetyRefusalError`; read as `GRADED_AGENT_ERROR_TYPES`), the trial finished, and grading produced finite rewards without reward errors; every exception recorded on the trial, its agent record and each step must be such an error, so a `NonZeroAgentExitCodeError` never counts | earned rewards remain `scored`; effective `exception_type` is null; raw Harbor exception evidence is retained |
| ungraded agent error | a finished attempt where every recorded exception is an exhausted budget (`error_policy.exhausted_budget`: its row counts the reward and grades; Harbor's `AGENT_EXHAUSTED_BUDGET` cause before 0.28), the verifier started at the root or a step, and there is no reward at either level and no reward error | ingestion scores `reward` 0 (`scored`) and marks a timeout-only zero with `_ge_timeout_zero` or another budget zero with `_ge_budget_zero` |
| void | Harbor raised an exception other than a successfully graded agent error, or a reward dimension is `errored`, and the attempt is not a failed attempt; decided by the trial-outcome query in `run_groups.py`, not by `attempt_outcome.py` | `exception_type` set or an `errored` reward row |

The Analyze board splits failed attempts into `agent`, `grader` and `system`
(`board_inputs.class_of_failure`) from, in this order, the job's failure reason, the regrade
link and recorded phase, the recorded image code, the exception kind and exit code in the recorded
message, and whether the agent started and what output it recorded. Only `agent` raises its agent failure rate; [Analyze board](analyze-board.md)
lists the rule.

The SFT and DPO export on both benchmark pages excludes failed attempts, no answers, refusals and errored rewards. A graded zero can serve as a rejected completion if the agent answered and the verifier scored it. The export leaves the original classification unchanged.

A step failure fails the whole attempt (principal, 2026-10-14): Harbor keeps running the
later steps and grades the failed one, so before this rule a step whose agent crashed in
setup or whose grader image did not build was stored as a scored 0, and an infrastructure
failure ranked as the model's result. A 0 now means the agent went through every step. It
applies on every lane and harness that runs multi-step tasks, at live ingest, in admin
grade admission (`cli_run_artifacts.py`), in CLI run imports (`cli_run_import.py`, whose
status is `failed`) and in `attempt-outcome-backfill`, which reclassifies stored trials.

For a grading-only replacement, identified by its source trial or source agent job,
live ingest classifies the replacement's step exceptions as verifier failures: it did
not run a new agent. A recorded agent failure on the source trial, or a failure proven by
the retained source agent record, still fails the replacement and leaves its rewards
uncounted. Source grader-step failures do not override the new grader's result.
Harbor's named grader exceptions keep their reasons; an unrecognized exception is
`grader_exception`, with its original step and message. This applies to docker, gke and
gcpbatch. Ordinary attempts retain their agent classification.
New grading replacements carry the source-agent outcome and trial id; later replacements
copy them. Docker and gke need an attested source trial to record a verified outcome,
while gcpbatch can also verify its retained agent phase without an ingested source trial. Ingest
stores an errored grade with its reason when the source check refuses. Unknown records
and legacy rows without provenance use the same source-evidence path; no rows are
backfilled. That path can accept an unattested source trial, tracked in #2472.
An ordinary source trial reclassified as an agent failure also errors a later
replacement grade, even if the replacement recorded an earlier successful outcome.
Once a replacement's score commits, ingest asks for the same source read again on the
committed rows and fails the score if the source failed meanwhile (see Backfill).
A source-only CAS replacement also errors when its verified source or a stored grader
trial linked to it has an agent failure; an absent source trial does not undo proof.
An agent-phase exception whose reward Harbor may count is recorded as unknown; the
existing source check and grading evidence determine whether a replacement grade counts.
On those lanes, a verifier-failed source whose completed agent steps record zero
tokens and no cost is withheld unless its job's answered gateway calls prove the agent
ran: the job ran exactly one trial, at least one request was answered (requests minus
failed), every agent output was recorded and every agent execution finished. A grader
exception with that proof counts as grading only. A multi-trial job's calls are shared
and prove nothing, so its source stays withheld, as do a failed agent and an unknown or
legacy outcome.

## Stored Claude Code soft refusals (2026-11-16)

A soft refusal is a Claude Code run where the requested model refused and the CLI went on
with a fallback model (the `model_refusal_fallback` stream event). Since harbor-patches#99
(pin `efd01db7`) Harbor raises `AgentSafetyRefusalError` for it and records `reward` 0 under
the requested model. Trials stored before that pin carry no exception and the fallback
model's grade. Ingest also filed most of them under the fallback model. It took
`resolved_model_name` from the trajectory's `agent.model_name`, which named the fallback
model, and a model group matches `evaluation_config.model_name`, which ingest derives from
it. On 2026-11-16, 56 stored trials held Claude Code's
"stopped by a safety classifier" notice in their trajectory, and 46 of them were filed under
the fallback model.

Claude Code logs two other stream events when its safety classifier stops the requested
model's reply. Since harbor-patches#100 (pin `d81a1977`) Harbor's `safety_stop_event` counts
both as the same refusal, however the CLI exits:
- `model_refusal_no_fallback`: no other model could go on.
- An `informational` notice whose content says the model's safeguards stopped a reply: the
  same model went on with the stop noted. An informational notice of any other kind is not a
  stop.

On 2026-11-16, 6 of the 56 trials with the notice carried one of these two events and no
fallback event: 4 `model_refusal_no_fallback` and 2 informational stops. The pass below keeps
its soft-refusal name and flag and repairs all three kinds of stop.

A provider's safety stop can end a run on any harness. OpenAI sends one sentence for every
category ("This content was flagged for possible <category> risk"), and before
harbor-patches#101 Harbor matched only the cybersecurity one. On 2026-11-17 two Codex runs
of gpt-6.1-sol (trials 43f664db and a7913d2c) hit the biology stop. Both were filed as
retryable `agent_environment_error`, and a7913d2c kept the verifier's 1.0. Three trials typed
`AgentSafetyRefusalError` by Harbor before #99 were also never relabelled: 0bbc2018 (Codex)
and 2718bcd6 and 0b023f03 (Claude Code). Since #101 Harbor holds the stop sentences once
(`SAFETY_STOP_PATTERN`, OpenAI's written for any category). Each installed agent can name
the part of its teed output its harness wrote (`harness_error_events`), and
`refusal_in_output` reads only that part. Today Codex and Claude Code name one; every other
harness's output mixes harness errors with model text, so its stored output is not read.

`attempt-outcome-backfill --include-soft-refusals` repairs them. It runs alone and pages
with `--job-id`, `--limit` and `--after`. Its candidates are trials of any harness whose
stored attempt failure names `AgentSafetyRefusalError`, and trials of every harness in
`refusal_readers()` (each pinned Harbor agent with an output file and a
`harness_error_events` filter), that carry no `_ge_refusal_repair`, are not labelled
`refusal`, and hold no top-level `AgentSafetyRefusalError`. The query has no lane filter, so
the relabel reaches trials from every lane (`docker`, `gke`, `gcpbatch`). A candidate typed
by Harbor is repaired from its stored failure on any lane. A candidate from a
`refusal_readers()` harness needs its retained agent output, which `read_agent_file` reads
from this host's disk or from the stored tree. A trial whose output is in neither place is
listed in `failed_trial_ids` and left as it is. A host-lane (`docker`, `gke`) trial is
therefore read only when its output was stored or the pass runs on that trial's worker. A
split run's top-level record
holds no agent exception, so the label is checked as well as the exception type. A trial
Harbor already typed a refusal needs nothing from this pass, even when its evidence does not
count and ingest gave it no label. A candidate whose stored attempt failure already names
`AgentSafetyRefusalError` (read by `stored_failure`, the `<type>: <message>` that
`_graded_failure_record` also reads) is repaired with that message, and its files are not
opened. This is a stop Harbor typed itself before GE recorded refusals: 0bbc2018
(2026-11-11) kept no retained files, so its stop could only be read this way. For every
other candidate it reads the harness's retained output file (`agent/codex.txt`,
`agent/claude-code.txt`) through the admin resolver (local tree or bucket) and asks that
agent class's `refusal_in_output`. The refusal and its message
are the ones Harbor records for the same output. A stepped trial is not read: its output
sits under each step, and on 2026-11-17 none of the 2,104 stored trials with steps had a
stop in its recorded errors.
A trial in a run whose public evidence is a projection (`protected_projection`, such as
`numeric-grading-v1`) is skipped before its tree is opened, as both retained-evidence
backfills skip it. That tree is the private original, so no public 0 is derived from it. On
2026-11-16 that covered 3 Claude Code trials, none of them among the 56 with the notice.

A trial with the event is rewritten, in one commit, as ingest stores the same record from
the new pin:
- Harbor's `exception_info` for the refusal and `ungraded_verdict`'s `{"reward": 0}`.
- `_ge_score_reason = refusal`, only when `refusal_scored_zero` holds on the rewritten record
  and the evidence counts (`timeout_grade_evidence`).
- One scored `reward` row of 0, with every other reward and criterion row removed.
- An empty `exception_type` column.
- `resolved_model_name` set to the requested `model_name`, and the evaluation settings
  re-derived for that trial by `backfill_evaluation_configs`.
- Its `harbor_run` job set `succeeded` by `_promote_graded_jobs` when a trial in it now
  counts (and not every attempt failed, the rule the demotion reads) and the job's
  stored errors repeat only failures of its repaired attempts (this one's, and each
  earlier repair's from its `_ge_refusal_repair` audit), because boards
  count only succeeded jobs. On 2026-11-17 all five stored stops sat in one-trial jobs
  that had failed that way.

The replaced exception, verdict, rows, model and settings are kept under
`_ge_refusal_repair`, and a trial carrying that key is never picked again. The trial and
reward writes fire the score queue's triggers, so the boards rebuild as for any score change.
A dry run applies each repair in a savepoint and rolls it back, printing the model each trial
was filed under before and after, and its old reward. The command exits 1 when a candidate
could not be read or repaired. A candidate with no tree, or with no output file in it,
counts as unread, and a repair counts as done only once its commit succeeds; until
then it is listed as failed. It never writes to the bucket. The retained files keep the
original record, and ingest upserts a trial row on conflict, so an ingest replay of one of
these jobs from its files would undo the repair.

## A grader that says it did not score (issue 1545)

A grader can write a reward and still say it graded nothing. The apex runner
(`apex-agents-v1.1-grader:0.1.0`) writes `final_score` 0.0 beside
`grading_run_status: "error"` and "Cannot compute score" whenever any check
crashed, even when the other checks passed. Before 2026-11-13 ingest stored that
0.0 as a scored zero: 84 production trials, all `grade_details.json`, counted in
means and leaderboards with nothing on the row showing the crash.

The details registry (`VERIFIER_DETAIL_FORMATS` in `verifier_details.py`) now
carries the grader's own statement: a converter puts the reason under
`UNSCORED_KEY` (`unscored`) in the detail it returns. The `grade_details.json`
row sets it when the run's `grading_run_status` is present and not `completed`,
naming the checks whose `status` is not `ok` ("N of M checks errored: <first
message>"), else the run's scoring error, else the status. A `completed` run with
an errored check keeps its score. `classify_grader_refusal` reads it from every root and
step dimension and fails the attempt in the verifier phase (`verifier_not_scored`,
retryable, not automatic), whatever reward the grader wrote. It runs after
`classify_verifier_phase` in live ingest (Docker and Batch lanes alike), admin
grade admission (`cli_run_artifacts.py`), CLI import status (`cli_run_import.py`,
with or without an agent error) and the ramp-up replay. The trial page shows "verifier failed ·
verifier_not_scored" with the reason, and Retry grading is offered as for any
retained trial.

The rule reads each grader's own declaration; a criterion error alone does not
fail the attempt. RewardKit records a judge that timed out as an errored criterion valued 0.0 and
still scores the reward; that remains a scored trial with an errored criterion
row, as before. A format with no such statement (RewardKit's
`reward-details.json`, `assertion_results.json`, `grading_details.json`) sets no
`unscored`; RewardKit's own refusal stays the reward-error document.

## A grader-stage job failure names Harbor's exception

When a `harbor_run` job fails at the grader stage with no runner reason, the worker's
`_record_terminal_failure` takes it from `job_demotion.stored_trials_failure`, which
reads the first trial, by start time, that recorded an exception. The rule that fails a
job from its stored trials lives in `ge_api.services.job_demotion`: `all_attempts_failed`
and `attempts_failure` (the ticket 166 demotion `_demote_failed_attempts` calls) beside
it. `grading_exception_reason` maps Harbor's `RegradeError` to
`source_evidence_invalid` (the recorded run lacks an input the verifier declares), a
Harbor grader-stage exception (`GRADER_EXCEPTION_TYPES`, which extends
`GRADING_ONLY_TYPES` with `ApiUsageLimitError` and `RegradeError`) to
`verifier_not_scored`, and any other exception to `grader_exception`.
`GRADING_ONLY_TYPES` (`attempt_outcome.py`, imported by `regrade_policy.py`, holding
`AddRewardkitDirError`, `AddTestsDirError`, `DownloadVerifierDirError`,
`JudgeCliCheckFailedError`, `JudgeCliStaleError`, `RewardFileEmptyError`,
`RewardFileNotFoundError`, `TaskImageBuildSetupError`, `VerifierOutputParseError` (including non-UTF-8 reward files since `harbor-patches#134`),
`VerifierTimeoutError`, and `VerifierTransportError` — where `TaskImageBuildSetupError`
classifies in phase `agent` on agent image builds and `verifier` on `tests:` builds,
which is why source proof is required) makes single-step jobs failing through
`job_demotion` fail at the `grader` stage and multi-step and Batch-attestation attempts
fail in the `verifier` phase (`verifier_not_scored`) when raising
`JudgeCliStaleError`, `JudgeCliCheckFailedError`, or `AddRewardkitDirError`. Proved
single-step source trials and proved final-step failures whose `step_results` list matches
every declared step in `task.toml` (`harbor_regrade_refusal`) admit grading-only regrade
(`source_agent_refusal`); a multi-step failure on an earlier step stops remaining steps and
still fails `harbor_regrade_refusal`. The job is retryable
when a judge's reward error failed it or Harbor's error policy row for the exception says a
retry can help (`grading_failure_is_retryable`): since issue 1863 a `VerifierTimeoutError` is
not retried; Harbor 0.28's table also names `JudgeCliStaleError` and
`JudgeCliCheckFailedError` as not retryable, while `AddTestsDirError`,
`DownloadVerifierDirError`, and exceptions the table does not name (such as
`AddRewardkitDirError`) are retried. The job's `last_error` carries `<type>: <message>`; the benchmark Runs list and a run group's child row render it in a failure trace whose label names the job's stage and reason and whose sentence comes from `web/src/data/failure-reasons.ts` (`FAILURE_REASON_LABEL`). `RunRead.failure_trial_id` correlates `last_error` to the matching trial (or lone trial; `None` when several trials disagree or the matching trial is hidden from the viewer in `subset_run_read` or in the `GET /runs` fallback `viewer_failure_trials`, which matches over every trial and drops a hidden match instead of naming another trial), and adding it to `RunRead` bumps `run_list_rows.SHAPE` so stored rows backfill automatically without a new migration. A message that says the task's own reference solution failed gets that meaning instead: no attempt can be scored until the task's tests or environment are fixed, so the trace names a task defect, not the agent's result. Like any `last_error`, that text is public
wherever the run row is (`run_public_read`, the part of `run_read` every viewer gets), though it can name the operator's checkout paths or a
command's output: the principal ruled on 2026-10-27 that a public run's error is meant to be
read. Trial pages and the trial stream still blank attempt messages for non-owners on every lane (`trial_read`, `_attempt_failure` in `trial_stream.py`): a reader through a share sees the code and phase. Only a failure with no recorded exception keeps
`grader_transport` ("its connection failed"). Before 2026-10-27 every grader failure got it;
migration `98edd63ee752` relabelled the 57 such jobs from their trials. The rule is the
same on every lane and for grading retries and fresh runs alike.

An agent environment error, a step's grading failure, a grader job's error and Harbor's
recorded refusal store `<type>: <message>` through `exception_detail` (whitespace
collapsed); a task or environment image failure stores the bare message. Each is cut to 500
characters by `bounded_message`, which keeps the first third and the end: Harbor puts a
failed command's stderr after the command, and an agent command carries the whole prompt,
so a head-only cut never kept the cause. The agent's own final message keeps its first 500
characters.

Graded agent errors count as completed across Local Docker, split GCP Batch,
and CLI task-run imports, including protected publication evidence. They are the rows of
Harbor's error policy table whose reward counts (`ERROR_POLICIES` in
`harbor/models/trial/error_policy.py`, `has_valid_reward` since Harbor 0.28): an exhausted budget, which is an
agent timeout or a context or output limit, or a refusal such as `AgentSafetyRefusalError`.
SE reads the table in one place, `ge_core/harbor/error_policy.py`, and adds rows only for
its own task image exceptions (principal, 2026-11-14: SE should not recreate Harbor's
rules; issue 1863). Before that SE kept Harbor's older `GRADED_AGENT_ERRORS` (a timeout and,
from 2026-11-02, a non-zero exit after a model call), so a split Batch refusal was stored as
a failed, retryable `agent_environment_error` and its grader's 0.0 was dropped (trial
804d2bd2 in RandomBench group 8720905a, 8 attempts in production). A non-zero exit now never
counts, whatever work it recorded: Harbor's table does not count its reward, and most are
infrastructure failures, such as a harness install that cannot create its home directory
(`EACCES` on `/var/lib/claude`). On split Batch, an error that Harbor's regrade copied
from the agent record is still the agent's, not the grader's
([two-vm-gcp-batch.md](two-vm-gcp-batch.md), STA-1564). Every exception recorded on the
trial, its agent record and each step must be such an error, so a refusal beside a
non-zero exit fails, while a step that refused or timed out does not fail a multi-step attempt whose grading completed. Without a
reward a refused step fails the attempt without retry. Since harbor-patches#99 Harbor
writes a refused step's 0 itself and stops the trial there. Ingest treats a typed
`ContentPolicyViolationError` on the completed agent record or an executed step as
proof of a model call. Other proven zero-model-call attempts, including a zero-usage
safety refusal without a recorded cost, and incomplete grader evidence still fail. An exhausted budget does not force a zero: Harbor's
grade, including credit for partial output, is retained. Since harbor-patches#125 the
one-machine flow (`SingleStepTrial`, Local Docker) grades a context or output limit too;
before it, Harbor re-raised that error and the trial ended void. Since harbor-patches#99 a
refusal is scored 0. Harbor records `reward` 0 for it in place of grading, live and in both
regrades, and ingest labels it `score_reason = refusal` (`refusal_scored_zero`). Grader timeouts, infrastructure
exceptions, cancellation, and incomplete evidence keep their existing handling. The
transcript and run list use the effective exception column; operators can still inspect the
raw Harbor record.
Since harbor-patches#109 (Harbor pin `326c62a9`, 2026-11-23) a multi-step trial's mean reward
divides by the task's configured step count, and a step with no verifier result counts 0: its
verifier failed, or it never ran because the chain stopped on a fatal failure, a refused step or
`min_reward`. A chain that passes 2 of 8 steps and stops used to record 1.0 and now records 0.25,
so a multi-step score with such a stop reads lower than before. Harbor's regrade uses the same
function. GE reads Harbor's trial and step rewards as written (`reward_dimensions.py`), less a team grader's
[declared seat scores](#seat-scores-and-seat-use), and computes no multi-step mean, so a trial stored under an earlier pin keeps the reward it was
graded with until it is regraded ([harbor-fork-chain.md](harbor-fork-chain.md)). Since
`harbor-patches#129` (Harbor pin `41ce858c`, 2026-12-07), `EgressPolicyFatalError` clears
`verifier_result` and aborts remaining steps while leaving earlier `step_results` rewards intact;
`reward_dimensions.py` (`is_fatal_egress_trial` used by `collect_reward_dimensions`) and ingestion (`results._ingest_rewards`)
treat `EgressPolicyFatalError` in the trial's `exception_info` or any `step_results` entry as
voiding every reward dimension (`{}, False`, with `authoritative = True` so previously ingested
step `TrialReward` rows are deleted).
A finished budget-exhausted attempt whose verifier started and left no reward
(`budget_zero_key`) scores 0. On Batch, the grader sidecars must have been checked
under attestation, or in a readable grader-only regrade backed by its source checks.
A Batch phase or binding mismatch leaves an attempt without a reward unscored.
Invalid local verifier evidence also blocks a synthetic zero when it prevented
reading the grader sidecars. A counted error preserves a successful grade
recorded on its step. When a sidecar is read, its aggregate errors must match
finite scored dimensions in the owning record’s canonical namespace, including
ordinal names for unnamed or repeated steps. Agent and grader records keep their
own grades.
Ingest uses `zero_reward_view` to write `reward: 0.0` and
keeps the raw Harbor result. A mix of timeout and another budget-exhaustion error
uses `_ge_budget_zero`; only timeout-only zeros enter the timeout counts. The
worker's `_promote_graded_agent_errors` accepts either zero marker for a `harbor_run`
with full inventory and a counted trial, provided some attempt succeeded
(`jobs_with_every_attempt_failed`). A verifier that never started, a NOT SCORED
verdict, a reward error, or proven zero model calls still blocks the score.
On Docker, GKE, and Batch jobs that grade in place, the current Harbor pin skips the
verifier for `ContextWindowExceededError`, `OutputTokenExceededError`,
`ContextLengthExceededError` and `OutputLengthExceededError` in its single-step flow.
Those runs remain unscored until the Harbor fix and pin update. Batch two-VM can grade
them and keeps its phase, source-trial, task-digest and manifest checks. A non-zero
agent exit or a refusal without Harbor's recorded reward still fails.
`attempt-outcome-backfill --include-graded-timeouts` writes the same 0 for
timeouts ingested before this rule and flips their jobs.
A budget zero requires a parseable finished timestamp and verifier timing. An
earned grade requires a finite primary `reward`. Cancellation and an incomplete
Batch grader remain failures to score. Valid aggregate errors superseded by a score for the exact same
dimension are neutral, matching ingestion. Root and step scores share the same
namespace and finite-value registry across admission, ingestion and protected CLI
validation. Other or malformed reward errors refuse completion, and oversized
numeric values refuse admission without aborting inventory. A stepped timeout checks usage across every completed step, so all-zero
steps remain failed attempts while a model call in any step prevents that verdict.

A reward error's text is the grader's own (rewardkit, run inside the task's verifier
container on every lane). Since harbor-patches#27 (pin `056edc7f`, 2026-10-09) a failed
Claude CLI judge reports the reason from its stdout envelope's `result`, such as "Prompt
is too long", instead of the first 200 characters of that JSON, which never reached it.
A trial shows the new text only once its task's verifier image carries that rewardkit.

`attempt-outcome-backfill --include-graded-timeouts --job-id <uuid> --dry-run`
previews historical repairs. Removing `--dry-run` clears timeout error columns
only where stored primary rewards are scored and no dimension errored. Failed
Harbor jobs become succeeded only when the full inventory passes the existing
completion and provenance checks and no separate `last_error` or `terminal_error`
remains. The
repair preserves cancellation requests, raw Harbor counters, and retry lineage.
Repair locks the page's submissions in job UUID order before trial rows, matching
terminal ingestion and replay; it never acquires a new job lock behind trial locks.
With `--limit`, repairs use exactly the trial IDs in the reported outcome page;
non-timeout rows consume that page and its cursor before later timeouts are repaired.
A rerun may reconsider a previously cleared timeout's job after its inventory or
separate error is corrected, without reporting that trial as newly repaired again.
The same flag rescores split Batch attempts ingest stored as failed
`agent_environment_error` on an agent error whose reward Harbor counts, in production the
refusals stored before issue 1863 (`_rescore_failed_graded_agent_errors`). A stored
non-zero exit is no longer selected: one still failed stays failed, and one an earlier run
restored is not failed again. Their grader trial keeps no agent record, so the
pass reads the exception type from the failure message ingestion wrote
(`classify_agent_record` writes `<type>: <message>` and `bounded_message` keeps its head),
the usage from the stored `agent_result`, and the grade from the retained
`verifier_result`. It restores the rewards that ingestion had set to `errored` /
`agent_failed`. An attempt whose stored rows hold any other errored dimension stays
failed. Those rows are the reward errors ingest kept, and the pass passes them to
`graded_agent_error` as its sidecar, as live ingest does. A judge's error keeps the
attempt failed because its kind is not `aggregate`. An aggregate error keeps it failed
too, because ingest stores one only on a dimension with no score. The pass requires the
same finished timestamp, evidence and model-call proof as the timeout repair. An attempt
whose grader attested `batch_grader_incomplete`, which ingest fails as
`verifier_not_scored`, also stays failed. This pass never writes a 0: it restores an
attempt only when its stored grade holds the primary `reward`. It is not paged by
`--limit`: the outcome cursor never visits failed attempts. A job flips to succeeded only
when a trial counts (and not every attempt failed) and its `last_error` and
`terminal_error` are empty or repeat the failure message of an attempt the job stores,
rescored now or still failed (a paged `--after` repair may reach only one of them); both
passes lock submissions in job UUID order before trial rows. The timeout repair also clears a one-machine trial's stored
`AgentSafetyRefusalError` column and leaves a stored `NonZeroAgentExitCodeError` one. Ingest deleted the criterion rows of every attempt it
failed, so an applied run then runs the verifier-details backfill on exactly the trials
both passes rescored (`backfill_verifier_details(trial_ids=...)`), reading the criteria back
from each retained tree, and prints `criteria_restored=`; a trial it could not read is named
as `criteria_failed` and exits 1. Re-running the outcome command finds nothing left to rescore,
so a run that stopped after its repair commits is finished with `verifier-details-backfill`,
which selects every attested, scored trial still lacking criteria. A dry run restores none: its trials
are still failed. Other split Batch agent failures still need retained source evidence and
re-ingestion. Since 2026-11-15 the verifier-details backfill stores criteria masked by the
run's exact credentials, as live ingest does, and a run whose credentials cannot be masked
is reported as failed and stores nothing.

Rules that keep it honest:

- **Unknown proves nothing.** Zero usage counters conclude "no model calls"
  only when every counter is present and zero, or when the gateway's own
  count of *answered* requests for the job is zero. A request the provider
  refused (`failed_requests`) reached no model and is not evidence. That count is
  the agent key's. A gateway judge's own key (`judge_usage`, STA-101) only sets
  `jobs.judge_cost_usd`, so the verifier's calls never count as the agent's.
  A stored request or failed-request count that is not an integer, a JSON boolean
  included, reads as no count, in `attempt-outcome-backfill` as in the regrade policy.
  A failed or cancelled job with no Harbor result can retain both metered costs.
  Those costs commit before the remaining terminal bookkeeping.
  If collection fails before ingest and no request was metered, the worker keeps
  the current terminal transaction so its cancellation history can commit.
  Terminalization retries retain available readings when result collection, ingest
  or later bookkeeping fails, including retained-evidence recording, failure
  classification and the result commit. If a commit loses its acknowledgement,
  the worker relocks and checks for the stored result before retrying. The spend-only
  row creates no trial or reward evidence and leaves result collection open.
  On a schema-programming error, the worker saves sampled spend in a savepoint
  before recording the failed attempt and restarting. If the spend write hits
  the schema fault, the worker rolls back just that write and continues to restart.
- **A recorded cost is a model call.** A provider bills only a call it answered, so
  `classify_agent_phase` names no agent failure when an agent record holds a positive,
  finite `cost_usd`, as its total or under one model in `model_usage`, whatever its
  token counters or a trajectory with no model step say. Claude Code meters a reply it refused
  under the model `<synthetic>` with every counter zero (trial f8adda3f, 2026-11-14,
  $0.039); that refusal keeps the grade Harbor recorded (its 0 since harbor-patches#99), live and in
  `attempt-outcome-backfill`, on every lane. A gateway count of zero answered
  requests still outranks the cost, and zero counters with no cost still fail.
- **A step that started no agent is not a missing agent.** Harbor sets
  `agent_skipped` on a step whose `setup.sh` exits 78, and
  `ge_core.harbor.step_agents` states that rule once. `classify_agent_phase`
  leaves those steps out of its usage counters and names no agent failure when
  every step skipped. `agent_outputs_recorded` and its SQL twin
  `trial_policy.agent_output` require no `agent_result` on them, so such a trial
  can still be regraded. Retained tokens, cost, trajectory inventory, agent time
  and the human-review boundary read the same rule.
- **Typed subscription-CLI model steps can prove execution.** Some subscription
  harnesses retain zero usage counters even after real model work. When no
  gateway count or separate batch agent record is authoritative, a retained
  ATIF step with `source = agent` and a nonempty `model_name` proves a model
  call. Free-form text and tool steps do not. An explicit gateway count of zero
  remains stronger evidence and still classifies the agent phase as failed.
  For graded agent errors, positive job-wide gateway counts cannot rescue proven
  zero agent usage: the calls may belong to a verifier or sibling trial. Unknown
  usage remains inconclusive; trusted agent ATIF calls can still refute zero usage.
  The reader uses the platform's 64 MiB ATIF bound (dated to the 2026-10-14
  measurement of 2.2 GiB peak RSS whole-reading a 64 MiB trajectory in
  `live_trajectory.py`). For split Batch regrades it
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
- **A user-funded run records the admitted provider model.** The job names the
  canonical model from submit (the login's gateway entry name stays on the route
  and at the gateway), and ingest writes the route's canonical name and provider
  into `agent_info`, `model_name`, and `resolved_model_name`
  (`_route_model_identity`). Results stay comparable across repeated submissions.
  A grader-only regrade is named by its source agent job's route
  (`_agent_model_identity`), since its own route, when it has one, is its judge's; its
  cost and tokens never come from that route's gateway reading (`_agent_gateway_usage`,
  `_gateway_meters_agent_cost`).
  Before this, a regrade of an own-key run was stored under Harbor's
  `harbor-endpoint/<provider>/<model>`, and the leaderboard refused it as
  `model_identity_unproven` (regrade 2677b870 of trial ee5357ea, 2026-12-19). The two
  regrades stored that way before the fix keep their rows; a new regrade replaces them.
- **A failed attempt's numbers are retained, not scored.** The verifier's
  values stay in the document; the reward rows become `errored` with kind
  `agent_failed`, and an aggregate reward-error sidecar for the same
  dimension is redundant, never a conflict.
- **A Batch grader attested incomplete still names why.** `batch_grader_incomplete`
  is invalid evidence, so its sidecars are never scored; the loader reads its
  `verifier/test-stdout.txt` for diagnosis only, and the attestation carries the
  judge's own refusal line (for example a provider refusing the judge model for
  a ChatGPT-plan Codex credential) instead of the generic "batch grader did not score".
  Launches, run groups, comparisons, team launches, regrades, and validity gates now
  refuse tasks whose `task.toml` verifier env forwards `REWARDKIT_JUDGE` with an empty
  or missing default when neither `REWARDKIT_JUDGE` nor `judge_credential_id` is given
  (except in-place `start_sh` runs; see `run-submission.md`). Harbor checks, earlier
  runs, in-place `start_sh` runs, or verifiers that do not declare `REWARDKIT_JUDGE`
  with an empty/missing default in `task.toml` can still reach their verifier with no
  judge selected and report that they did not score.
  A regrade-only job (no agent phase of its own) never reaches `batch_attested`.
  When its grader phase checks out it is stamped `batch_regrade_agent_elsewhere`,
  which counts like `verifier_isolation_unproven` and stores the per-criterion
  results of each trial that finished grading, while agent model calls stay
  untrusted; a trial that raised or whose verifier result holds no rewards reads no sidecars, and
  its stdout is read for diagnosis the same way. Its mounted agent digest is laid out
  under the source job's id (`regrade_source_job_id`), and ingest reads the source
  agent trial there (#2524): the stored trial takes that run's window, token usage and
  retained metrics. The agent trial's `lock.json` task digest is read only to check,
  for a source-only regrade, that it matches the source job's task digest (or, when
  `harbor_job_config["start_sh"]` is not `None`, the expected digest rebuilt from its
  pinned archive and frozen `start_sh.members` by `expected_source_task_digest`, verified
  against a fresh DB read of the source's task and copy inputs under lock and on
  post-commit recheck, STA-1727); `Trial.task_digest` keeps the grader lock's digest,
  which may differ (#2563). A failed grader phase stays
  `batch_phase_not_succeeded`. `verifier-details-backfill` stores the criteria of scored regrades
  ingested under the older stamp. Any stdout with a line left after box decoration
  is named; a tab-only line is not. The detail prefers an ERROR line, then a
  `[<grader>] NOT SCORED`, line-start `NOT SCORED` (a leading `|` is the box, not
  part of the line), or `HARD FAIL` line (plus the exception that ends a traceback).
  When none of
  those is present, an unscored regrade says `grader did not score; its last
  output:` plus that line. An incomplete Batch grader says the same, unless the
  trial recorded an exception other than a missing reward file or the agent's
  own exit: then the text is `batch grader did not score:` plus the type and
  its message, then `its last output:` plus the line. On 2026-12-07, 10 of the
  129 last-line rows were VerifierTimeoutError and the other 119 were
  RewardFileNotFoundError. The same day, 3 rows had both an ERROR line and a
  refusal; each ERROR line was the judge rejecting its model, which explains
  the refusal, so an ERROR line stays first. A verifier outside Batch still
  needs a refusal line. A regrade that printed nothing is not given either
  message. The generic `batch grader did not score` stays when an incomplete
  grader printed nothing and the trial has no exception type, or the type is
  the agent's own exit. Otherwise that message is `batch grader did not score:`
  plus the type and its recorded message, and both that blank-stdout path and the
  last-line-with-exception path read Harbor's `retry_can_help` table only for
  `GRADER_EXCEPTION_TYPES` other than `RewardFileNotFoundError` (`JudgeCliStaleError`,
  `JudgeCliCheckFailedError`, `VerifierTimeoutError`, `RewardFileEmptyError`,
  `VerifierOutputParseError`, and `RegradeError` stay non-retryable, while
  `AddRewardkitDirError`, `AddTestsDirError`, `DownloadVerifierDirError`,
  `TaskImageBuildSetupError`, `VerifierTransportError`, and `ApiUsageLimitError` keep
  `retry_can_help`; `RewardFileNotFoundError` with or without stdout and every exception
  outside `GRADER_EXCEPTION_TYPES`, such as `CancelledError` or `AuthenticationError`,
  stay retryable as before).
- **Every failure detail is scrubbed** before it is persisted or shown.
- **The job follows its trials.** A Harbor-succeeded job whose every retained
  trial has an attempt failure or a Harbor exception is demoted to `failed`.
  Pure GE attempt failures keep the first trial's explicit classification,
  except that a grading-only job (`retry_of_trial_id`) is failed at `grader`
  whatever phase the attempt names, since it ran no agent (issue 2419).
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
  (`FAILURE_REASON_LABEL`); an operator's Retry failed reruns the agent and an
  operator's Regrade grades the retained output again (2026-10-07; before that Retry
  failed regraded).
- **A succeeded job can move to failed after a backfill.** A later failure path
  (`fail_stored_attempt`: the attempt-outcome backfill and the grader-refusal pass)
  can fail the last counted trial of a job the terminal pass already acked
  `succeeded`; every `harbor_run` job on every lane can move (the query has no lane
  filter). Each path then runs `job_demotion.demote_failed_jobs` for the jobs it
  hit, in a fresh transaction after its own commit, and the worker runs it again in
  `finish` after the ack committed, so whichever side commits second reads the
  other's trials and no lock is taken. The command also demotes every `succeeded`
  `harbor_run` job already holding a stored failed attempt
  (`jobs_with_stored_failures`), so a backfill stopped between its trial commit and
  its demotion heals on the next run (`--job-id` limits that to the one job); a dry
  run demotes nothing. The command schedules no automatic run-group retry for a job
  it demotes; only the worker's `finish` does. The demotion fails a
  still-`succeeded` job whose trials all failed with the terminal pass's own
  classification (`attempts_failure`, else `stored_trials_failure`), and writes
  `status`, `terminal_status`, the error columns and `failure_*`, all watched by the
  `job_submissions` live-change trigger (live-events.md), so open pages update. It
  then rereads the trials and puts those columns back for a job a soft-refusal repair
  restored meanwhile: the write waits for a repair holding the row, so the reread sees
  its commit; a repair that starts later finds the job failed and applies its usual
  promotion check: matching errors, full inventory, a counted trial, and not every
  attempt failed, the same rule the demotion reads.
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
  excludes a trial once a successful, completely graded replacement of it exists,
  and excludes a replacement trial once a later such replacement of the same
  original exists, so repeated regrades never double-count one agent attempt in run
  or dataset grade queries. "Completely graded" is `complete_grade`: the primary
  `reward` scored and no dimension errored. Since PR 1135 a regrade whose job
  succeeded but whose grader errored or wrote nothing replaces nothing, so the run
  keeps its last complete grade on the runs table, run groups, leaderboards,
  comparisons and the trial page, in every lane; before, that run dropped out.
- **A regraded trial shows its regrade's grades.** `GET /trials/{id}` on an original
  attempt names the trial of its newest succeeded, unpurged regrade in
  `grading_retry_trial_id`, the one `authoritative_trial` counts, with a complete
  grade (a later pending, failed, errored or purged regrade does not hide or replace it), and the Grades panel on the
  task workbench and the trial page loads that trial's rewards and criteria with a
  "regraded" tag (`fetchTrialVerifier`, every lane), keeping the original's grading
  when the regrade cannot be read. A regrade's own page shows itself. The original's
  rows are unchanged; the field is filled only for the trial's submitter, and only when the
  request leaves `grading_actions` on (the default), as the other `grading_retry_*` fields are.
- **Another judge's grading is never the counted grade (2026-10-23).** A regrade job
  carries `grading_purpose` (`job_submissions.grading_purpose`, migration
  `d8e2a61f4c97`): `replace` (every regrade before, and the default) or `additional`,
  another judge's grade of a scored run. `authoritative_trial`
  (`services/api/src/ge_api/services/trial_policy.py`) lets only `replace` regrades
  supersede or outrank, and never counts an `additional` grading's own trial, so it is
  not a replacement, never takes a run's score, and a later `replace` regrade still takes
  the run whatever additional gradings exist. The dataset leaderboard's attempt count,
  `grading_retry_trial_id` (`replacement_gradings` in `services/jobs.py`, used by
  `trial_projection.py` and `round_completion.py`) and the run-group regrade slot
  (`run_group_retries._trial_regrade_job`) read `replace` regrades only, and
  `active_task_job` ignores an active additional grading, so one never blocks a regrade,
  a retry or a launch. An additional grading writes only its own new job and trial
  (Harbor names each trial with a fresh uuid4); the projector changes only differing
  derived rows (`trial_outcomes`, `trial_grades`, `job_outcomes`,
  `trial_metric_values`), and a score drain advances an affected job's outcome
  timestamp if its maximum did not otherwise move. Its own
  `trial_grades` row has `counted` false. `GET /trials/{id}/gradings` lists every grading
  of the run a trial stands for, the counted one first, then the original, then regrades
  oldest first, each with its judge, reward and criteria (a grading with no trial yet,
  queued, running or failed before Harbor, is listed by its job status with `trial_id`
  null, to whoever may see the job and to the run's owner), and the trial page shows that
  list under the verdict ("Gradings of this run") once a run has more than one,
  re-reading on each change to the trial or a pending grading's job. A replacing regrade is marked `counted` only once
  its job succeeded and is unpurged, as `authoritative_trial` keeps the original counted
  until then; the run's own job is never gated by its status there. Every
  lane: none of these reads branches on the lane. Both purposes are spelled once, as the
  `JobSubmission.replaces_grade` and `JobSubmission.adds_grade` hybrids
  (`db/tables/jobs.py`), which every read above uses. The run list (`list_runs`,
  `GET /runs`) never lists an additional grading as a run of its own, at any status and
  on every lane; it shows only in Analyze, on the trial page and in the export. Deleting
  a run (`owned_run_deletion`) takes every additional grading of it, whoever added it,
  so another user's judge never holds the owner's delete back.

## Two axes, never summed

Run-group reads materialize the selected groups' per-trial reward status summary
once per query before counting outcomes. Public and private benchmark groups use
the same summary; outcome precedence and retry authority are unchanged.
Outcome counts use trial-ID membership in the summary's errored and scored sets,
avoiding a join that repeatedly scans the summary for each trial.

Retained job metrics use membership in the authoritative `(group_id, task_id, job_id)`
set instead of joining that set to every lineage job. A job remains authoritative
when its current slot count equals its retained lineage slot count, or when it
succeeded and any slot still runs it (a shared job whose void trials were rerun keeps
its counted trials). This lookup is shared by public and private run-group reads.

A run group reports two partitions of the same children:

- **Task axis** (`progress`): jobs by status. `failed_count` counts jobs,
  including jobs that never produced a trial (capacity, configuration) and
  jobs demoted by their trials.
- **Trial axis** (`attempts`): trials by outcome (`scored`, `failed`, `void`, `unscored`).
  `no_answer_count` is the subset of `scored` whose verifier never judged;
  `refusal_count` is the subset whose agent refused the task, and an attempt
  holds one score reason, so none is in both. `complete_count` is the sum of the four outcomes; `total_count`
  is the planned trial count. A void or failed trial of a succeeded job that an operator
  reran (`void_trial`) is netted out by the trial each rerun names
  (`run_group_attempt_executions.replaces_trial_id`, `net_of_reruns`), so the four still
  add to the plan and the counts match the listed trials. A trial a completed
  trial-page regrade superseded (`authoritative_trial`) counts as scored and leaves the
  list (`regraded` in the lineage). Since 2026-11-27 a one-slot job's slot whose trial a
  `replace` regrade is still grading (status in `GRADING_REPLACEMENT_ACTIVE`, moved from
  `services/jobs.py` to `trial_policy.py` so `run_group_settlement` can read it) or has
  superseded is held (`_regrade_holds_slot`): it is neither failed nor awaiting
  automatic retry, and no operator or automatic retry reruns it. `metric_jobs` keeps a succeeded job while any slot still runs it. Each task
  row and lineage card lists the void trials with their exception type
  (`group_trial_outcomes.py`).

A demoted job appears in both axes once each. The UI shows each axis's own
failed count and never adds them. Drill-down from a child or a lineage entry
goes to the exact run (`/tasks/<task>?job=<job>`), and a lineage chip is toned
by the execution's status, not by current/replaced.

## Run-facing projection

The API run service projects retained trial IDs and reward summaries. Shared
`trial_policy.py` excludes a predecessor only after a successful retry has
produced a completely graded replacement trial. `reward_policy.py` prefers the `reward` dimension,
then the highest available dimension for display; run summaries aggregate those
retained values. This presentation policy does not recompute Harbor metrics.

For a CLI proxy trial the recorder recognizes the agent and judge independently.
It checks the retained base URL, credential variable and host list against the
selected CLI channel. The public configuration identifies the proxy roles and
omits the endpoints and keys. Since 2026-12-21 the roles and the model's reported
provider are in `model_provider` (`api-proxy-<roles>-<provider>`), and `model_name`
is the model's own name; before then the name read `proxy-<roles>/<provider>/<model>`.
An unrecognized environment still leaves the configuration unresolved.

Every newly ingested trial also projects a public-safe evaluation configuration
from the retained result: resolved model and provider, harness and observed
harness version, credential funding source, reasoning effort, admitted
performance-affecting agent options, runner-selected environment type/source-build
posture (the Docker lane's pinned environment projects as plain Docker: its pins
are the digests the job froze), and the job's judge backend/model/effort selectors. A task-default judge
with a credential also records that credential's public provider. Direct
subscription CLIs validate the requested route against their provider registry,
reading the model Harbor recorded either split from its prefix or, as Harbor 0.25 writes
a name LiteLLM cannot place, whole and equal to the name requested (`_native_identity`, 2026-11-11);
persisted `JobGatewayRoute` presence proves gateway delivery independently of who
funded it and selects the runner's harness-specific agent channel plus
OpenAI-compatible verifier channel. The canonical JSON document and its SHA-256
digest are stored together; the digest covers every key but `judge` (since
2026-10-08, see Community benchmark leaderboard) and `credential_source` (since 2026-10-30, so
an API key and a sign-in of one setup fill one round); missing harness/model identity, a moving Anthropic
alias, malformed options, incomplete gateway environment, or any untracked kwarg
leaves both null because compatibility cannot be proven. A verifier's retained env may also
carry the runner's own `VERIFIER_RUNNER_ENV` names (`LITELLM_DROP_PARAMS` and the judge CLI
minimum pins); they never enter the identity, so such a trial still resolves and groups. An omitted agent or judge
effort is recorded explicitly as `provider_default`, while an absent judge is
`task_default`. `evaluation_config` reads a judge's effort from its own row's selector
(`judge_effort_env`), so claude-code (`CLAUDE_CODE_MODEL_EFFORT`) and routed judges
(`REWARDKIT_JUDGE_EFFORT`) record theirs as codex and agy do. Since 2026-11-10 a launch gives
every judge that takes a level one, so `provider_default` remains only on earlier runs and on
a judge with no levels (a self-hosted endpoint, an agy Claude slug). A campaign compares judges by model and level only (principal, 2026-11-28): the model reads as `<provider>/<slug>` under the provider row's Harbor prefix, so the claude-code CLI, the Anthropic route and a saved Anthropic key name one judge, while agy, OpenRouter and a selector the registry cannot resolve keep their own; it reads a record with no level as the level a judge naming none runs at now (`_judge_key` in `evaluation_config.py`, [campaigns](campaigns.md)). Credential identifiers, worker lane, paths, registry coordinates,
and rejected option values are never part of this public identity.

A run's model identity comes from its route. A gateway-routed run must name the
harness's gateway channel prefix; a run without a gateway route on a harness that also
has a channel (grok-build's channel is `openai/`, its own provider `xai/`) resolves
through that harness's provider row instead. Until 2026-10-19 such a native grok-build
run was left unresolved, so its runs reached no leaderboard and no group editor listed
the harness; `evaluation-config-backfill` fills in runs recorded before the fix.

A harness version pinned through the release row's Harbor kwarg (see
[Harness release catalog](harness-release-catalog.md)) is not an agent option: the
projection lifts it, and agy's `version_digests`, out (`HarnessRelease.pin_kwargs`) before option admission and keeps the trial comparable
only when the pin passes the row's shape check and equals `agent_info.version`,
which Harbor echoes from the pin. A pinned trial therefore groups under its
release exactly like an unpinned trial that observed the same version.

Harbor records an installed CLI's whole `--version` output as `agent_info.version`, warnings
included (OpenHands printed two Python warnings above `OpenHands version: 0.62.0`, 489
characters, 2026-10-28). Ingest reads it through `bare_version` (since 2026-11-13): a value
that is already a bare version stays, else the version on the output's last line, else
`unknown`, which leaves the evaluation configuration null as Harbor's own `unknown` does. A
`v` printed before the version is dropped, so `v1.2.3`, `cli v1.2.3` and a `1.2.3` pin name
one release.
`agents.version`, `trials.agent_version`, the pin check and the configuration's harness
version all read that value. The retained payload keeps what Harbor wrote, since a receipt
replay compares it. A round stored with the full text keeps it until a repair rewrites it,
but re-ingesting a trial of it (same trial id) stores the bare version and its digest on that trial.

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
terminal streamed transcript keeps the recorded version fields it would otherwise drop, whether or not the trial was pinned; a trial watched by its live reference looks its recorded row up under the ingested id its terminal event names, without putting the page back into loading. The task page of a task that names a log opens no such stream and finds the recorded row through the job ([ADR-0097](../adrs/adr-0097-a-task-names-its-live-log.md)).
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
read. A round groups trials by setup, including model, harness version and
reasoning effort. It leaves out the judge and funding source (`ROUND_EXCLUDED_PATHS`). A runner-bound Codex or Antigravity OAuth file remains
comparable when Harbor retains a masked path or its unexpanded `${NAME}` template,
unless the job's agent credential names another provider; a job whose binding was
deleted is read as the harness's one sign-in provider. The path itself is never
identity or public output. A retained grader secret in Harbor's own masked shape
(`****`, or 4 + `****` + 3 characters) counts as redacted, like `[redacted:…]`.
Time limits on getting ready (`agent_setup_timeout_multiplier`,
`environment_build_timeout_multiplier`) are not identity; the task-time ones are.
An Antigravity run launched before the `antigravity/` route prefix, as
`google/`, `anthropic/` or `openai/<model>`, is the Antigravity provider's model
(`ModelProvider.earlier_prefixes`). A run with no judge selectors in job rows or reviewed
launcher settings takes its judge from the grader env; an empty selector there means unset, and
a direct judge whose provider has one sign-in kind (agy) is read as signed in with it,
except on a GCP agent run before 2026-09-22 (`predates_gcp_role_isolation`), where
a missing judge binding stays unproven and the run unresolved.
A grader env's `REWARDKIT_MODEL` equal to an API judge's selector, on a job that named
no judge model, is the runner's fill (`api_judge_model_fill`; see the verifier handoff
in run-submission) and leaves the record and round as they were before the fill; the grader
env fallback also leaves out that fill. Any
other judge selector the job never named leaves the trial unrecorded as
`agent_option_not_accepted`, on the local Docker lane and the GCP Batch lane alike.
On single-agent runs, distinct agent and judge credentials remain comparable because the runner delivers
them through separate role channels, so the judge credential never reaches the
contributed agent container. Historical GCP runs submitted before 2026-09-22 remain
unresolved because they predate the metadata and Compose host-control guards. A fresh run remains intentionally unresolved when one
gateway key exposes a distinct judge model. A grader-only replacement gives no agent that
gateway key. Teams follow the [scoring rules below](#team-scoring).

Why a trial has no record (issue 1777, 2026-11-13). `evaluate_configuration` in
`evaluation_config.py` returns the record and digest, or the `UnrecordedReason` label of the
check that stopped it (`evaluation_config()` keeps its old None for callers that only need the
record). Ingest, the persisted-source re-evaluation and `evaluation-config-backfill` all write
the label to `trials.evaluation_config_unrecorded` through `configuration_columns`, so a trial
holds a record or a label, never both (`ck_trials_evaluation_config_or_unrecorded`, migration
`7c4e1a9d2f60`, added NOT VALID and validated after that commit, so the scan blocks no writes). A regrade whose source quantization cannot be
proven stores `regrade_source_unproven`; a payload the reader cannot parse, `record_unreadable`.
Each label's sentence lives once, in `UNRECORDED_REASON_TEXT`, and the API sends it beside the
label (`UnrecordedReasonRead`); a trial ingested before the column, or holding a label no longer
in the registry, reads "No reason was stored." Ingest also logs one warning line per ingest of an unrecorded
trial. Every read names a reason only for a trial the leaderboard would count but for its record:
no digest, and `leaderboard_counted_trial` in `trial_policy.py`. That predicate is the leaderboard's
own `counted_trial` (finished, no exception, a complete grade, an answer or real work) plus
`authoritative_trial`. The trial reads apply it through `leaderboard_counted_trial_ids` in
`trial_projection.py`, beside `trial_read`; the run and group tallies apply it directly. A failed, void, unscored or
unfinished trial, or a no-answer with no output, is off the leaderboard for that reason and names
none, and so does a trial
a completed regrade replaced: the regrade names its own. The run group, whose regrades run in
jobs outside its slots, counts a replaced trial by its regrade's reason (`regraded_unrecorded`). The reads:
`TrialRead.leaderboard_unrecorded` (trial list, detail and the observability snapshot),
`RunRead.evaluation_configuration_unrecorded` counting the run's authoritative such trials by
label (`evaluation_configuration_unresolved_count` still counts every authoritative trial with
no public record), and `RunGroupRead.leaderboard_unrecorded` counting the group's. Migration `7c4e1a9d2f60` widens the `trials` update ask so a change to either column
recalculates the group's stored summary (`run_group_summaries.py`). The web shows no notice
for these labels on any page or lane (2026-12-18: the "Not on the leaderboard" notice was
removed from the trial header, task runs table, runs list, completed-runs table and run groups).
The campaign board keeps its own scored-not-counted tile mark, which links to the trial page.
An own-key run's agent entry is stored under `<provider>/<model>` without the gateway
channel's prefix (`_route_model_identity` in the worker); `_stored_gateway_model` accepts that
name when it does not start with the channel's route, so every own-key provider records on
every prefixed channel (trial ee5357ea, Gradiated on pi, was refused as an agent option). The backfill prints `unresolved because <label>: <count>` per label and, unless
`--dry-run`, stamps each label on trials that still have no record. Each label write checks
the job, payload, credential source, model and stored label it read, as the record write does;
a trial an ingest changed meanwhile keeps the ingest's label and is reported raced, not counted.

Controls the runner sets for itself are not identity (2026-10-14). On every run (prebuilt-image
tasks included since 2026-10-28) `local_runner` adds the
agent's model hosts to `agent.extra_allowed_hosts` and its setup
hosts to `environment.extra_allowed_hosts` (`harness_hosts.run_hosts`); Harbor 0.24 also
writes `environment.stream: false`. `evaluation_config` removes both host lists only when
`runner_route_hosts` reproduces them from the harness and model; a gateway-routed run
may add exactly one endpoint host (its gateway). A model list recorded before a host in its
row's `added_inference` joined (agy's `www.googleapis.com`, 2026-11-25) matches the row
without that host, so it is the same run. The environment list may be empty (runs
ingested before 2026-10-12, or since 2026-12-16 when `baked_cli.probe_job_baked_clis` proves
every active agent CLI and `stdbuf` are already baked into the restricted task images and
withholds setup hosts), or hold this harness's setup hosts plus other offered harnesses'
(`offered_setup_hosts`), since one job's agents share one environment. Companion hosts
(`host_companions.py`, including `releases.astral.sh`, `static.rust-lang.org`,
`download-r2.pytorch.org` and `iojs.org`)
are compared out on both sides only when their registered parent is also present,
so a list recorded before a companion row existed is the same list. A nested parent
remains when its complete row adds hosts not covered by other kept parents; an incomplete
nested row leaves its independent hosts in the list. A standalone
companion remains an independent host, and the runner's own hosts must appear in the
recorded list, so a host the runner needs independently (claude-code's `nodejs.org`, whose
own row adds `iojs.org`, even beside `deb.nodesource.com`) still counts. Every offered harness's
setup list includes `github.com` with `codeload.github.com`, `release-assets.githubusercontent.com`
and `raw.githubusercontent.com`. It also includes `dl-cdn.alpinelinux.org` with Alpine 3.25's
`cdn.alpinelinux.org`, regardless of the task's build policy. The comparison drops these
companions from the required list and keeps their parents, so older records that include
the parents but lack the companions still match. After normalization, any recorded setup
host outside the offered set leaves the run unresolved, as does `stream: true`.
From 2026-10-11 to this change every fresh trial was left unresolved by
these fields, so no leaderboard gained a run; `evaluation-config-backfill` resolves them.

Harbor 0.25 (the 2026-11-11 pin) records three more things the runner or Harbor writes on every
run, and `evaluation_config` reads each as no change to what ran. `local_runner` sets
`environment.kwargs.auto_mounting: true` so a trial's logs stay mounted live; a run recorded
before the pin has no such key, and any other value leaves the run unresolved. Harbor records
four agent fields at their defaults (`model_api_format`, `model_api_key_name`, `base_url`,
`skip_model_parsing`); a value other than the default leaves the run unresolved. A blank
credential in a retained env is stored as an empty string, where 0.24 masked it as `****`,
and both are the runner's blank. A run stored in a route's 0.24 form is read under that
form: the aider, nemo-agent and grok-build rows list it in `earlier_gateway_channels`, and
`_recorded_channel` picks the first earlier channel whose model prefix and fixed kwargs the
stored agent carries, so an aider run named `openai/openai/<alias>` keeps its model identity.
Harbor 0.28 (the 2026-12-05 pin) adds three trial fields at their defaults:
`schema_version: 1`, `override_error_policy: {}` and `environment.record: false`.
`evaluation_config` reads each as no change to what ran, and any other value leaves the run
unresolved, since a changed error policy or a recorded SSH session changes how the trial ran.
Harbor 0.32 adds `atif_versions: null` and `atif_allow_major_conversion: false`.
`evaluation_config` admits each only at that default, on every lane, so a trial that asked for
an ATIF version or a conversion is left unresolved (`agent_option_not_accepted`).
`test_evaluation_config_runner_fields.py` renders a config
through `local_runner` and Harbor's own `TrialConfig`, so the next such field fails there.
A test renders a job through `local_runner`, expands it with Harbor's `TrialConfig` and
requires a resolved configuration, so a new runner or Harbor field fails there first.
The plain, pinned-image and source-build Docker adapters retain that identity with
the runner's `kwargs.stream: false` and `kwargs.requested_docker_stream: false`
pair, written `kwargs.enable_ssh: false` in place of `stream` since Harbor 0.28. The projection admits only their known import paths and the exact boolean
pair, then applies the existing image-pin or source-build checks; partial pairs,
changed values and other kwargs leave the run unresolved. A 0.25 pair and a 0.28 pair of one
setup have one identity. Older configurations
without the pair remain comparable, and `environment.stream: true` stays unresolved.
Since 2026-10-25 the runner also puts each CLI's update switch (`[update_off]` in
`ge_core/pinned_clis.toml`) in its agent's env and every switch in the verifier's env, on
every lane. `evaluation_config` admits those names with any value, so a run resolves the
same with or without them, and earlier runs keep their configuration.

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
repeating targets already represented by resolved configurations. It has no
Configuration column since 2026-10-16 (`completed-runs-table.tsx`, every lane): a run's
continuation and skill-overlay notes show under its Harness cell, and whether its
configuration resolved is not shown in the table.

A self-hosted run resolves an evaluation configuration since 2026-10-06, on every
lane, so it can join comparisons. Its identity is
`model_provider` `self-hosted`, `model_name` the server's own model id, and
`model_quantization`; `model_parameters` holds every value the route froze for the
model (each set sampling field, and `context_length`), and since 2026-10-06 `compact_at`,
the token count the agent was told to compact at, when its own compaction setting was
sent (`run-submission.md`, "Compaction switch"). Two runs compare equal only when
all of these match, whoever's endpoint served them, except `context_length` and
`compact_at`: since 2026-12-20 (ADR-0070) both are recorded but listed in
`ROUND_EXCLUDED_PATHS`, so runs that differ only in window or compaction point share a
round, and a board row shows the remaining values (`round_model_parameters`), never a
window. When those two were its only values, `ROUND_OPTIONAL_KEYS` drops the emptied
`model_parameters`, so such a run is the round of one that froze none. Migration
`1ae50c8d0c40` re-keyed the stored trials. The key is absent on a run that
froze none, and is left out of the public digest then, so no hosted configuration's
digest moved. Until 2026-10-06 such a run was left unresolved on purpose (#473), because
its only name was the gateway alias, which names an endpoint, not a model.

Live ingest reads the endpoint model through the same `self_hosted_route_facts` the
backfill uses, once per job, for the job the agent ran in (the source agent job on a
regrade); until 2026-10-14 only the backfill did, so every self-hosted trial was ingested
unresolved. Both also judge the agent's gateway channel by that job's route and the
grader's by the regrade job's, so a regrade whose credentialed judge left it routeless
still resolves. A regrade's configuration is likewise proven under the source agent job's
credential source (`configuration_credential_source`), not the judge's its own job carries, so
a sign-in agent regraded by an API-key judge resolves (until 2026-11-03 it stayed unresolved),
and `evaluation-config-backfill` re-proves a regrade whose stated source differs from its source job's.
A setup marked `launcher: "package"` is exempt from that comparison because its funding comes from
the agent launch bindings.

A run stored before the change still carries the alias as its model. Its row is not
rewritten; `evaluation-config-backfill` names it by the endpoint model its route's entry
still serves (`self_hosted_route_facts`) and records the quantization and sampling its
route froze. Its context window was never frozen and is not recorded, and a run whose
endpoint model is gone stays unresolved. A run-group fingerprint adds the quantization
and context window (`model_build`) only for a route under the model's own name, so a
group launched under an alias keeps its digest.

Since 2026-10-07 a run on an Unsloth Studio model whose load set a KV cache type or
extra `llama-server` arguments records them under `model_load_settings`, a key of its
own beside `model_parameters`, which stays numbers. Both can change a model's answers,
so two runs that differ in either are two configurations and two run-group cohorts
(`model_build` takes the same two). The key is absent when the load set neither and is
left out of the public digest then, so no earlier digest moved; a run from before the
change counts as having set neither. The write-time projection and the backfill read
a route's frozen values through one function (`_parameters` in
`evaluation_config_lineage.py`), so they record the same document. Speculative decoding
mode, GPU memory mode and lanes are frozen on the route and shown with the run, and are
in no configuration. The leaderboard's key allowlist and validity check, its public and
incomplete-round projections and `EvaluationConfigurationRead` all name the key; a
document with a key they do not name is dropped as invalid. Every one of those reads,
and a run's `evaluation_configurations`, carries the extra arguments as a fingerprint
(`published_load_settings`), never as text, and the public digest is taken over that
form, the incomplete round's included; the stored document keeps the text. `RunRead.model_load_settings` gives the text
to the run's submitter or an admin (`viewer_owns`) and the fingerprint to anyone else who
may see the run, on every
lane.

`RunRead` also carries `model_quantization`, `model_reasoning` (`supports`,
`default_effort`) and, since 2026-10-04, `model_sampling` (the set fields only, null
for the server's default), read from the frozen `job_gateway_routes` row, null for any
non-self-hosted route, except that since 2026-10-19 a catalog route returns the
`model_reasoning` it froze (whether the model takes an effort, and the provider's
advertised default), so a gateway run with no chosen effort reads `model default: <effort>`. The completed-runs view shows the recorded `model_parameters`
under the model, or the route's sampling when no configuration is recorded
(`runSamplingLabel`). Since 2026-10-07 `RunRead` and `JobSubmissionRead` also carry
`model_load_settings` and `model_parallel_slots`, what a Studio model's route froze,
and the same label lists them after the sampling.
The completed-runs view appends `· <quant>` to a submitted alias unless the
alias already ends in the quant.

Since 2026-10-06 a self-hosted run on a model whose server reports a thinking switch
records a literal `reasoning_effort`, `on` or `off`: the value its route froze
(`model_sampling_reasoning`), which `evaluation_config` moves out of the frozen values
into `reasoning_effort` and so never repeats under `model_parameters`. Two runs that
differ only in it are two configurations. The completed-runs view shows the literal,
taken from the recorded configuration or, before one is recorded, from the route's
frozen value, and no longer lists it among the parameters. A run frozen before the
change, or on a model with no measured switch (a style with effort levels, a plain
llama.cpp server), still records `provider_default`, and the view then says what the
server stated: `model default: <effort>`, `model default (reasoning)`, or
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

A run that sent no effort stores `provider_default`, and since 2026-11-09 no page prints
that word. The level that ran comes from the CLI's own session log, read at ingestion
through the provider row's ordered `effort_log_fields` (`<entry type>:<dotted path>`): Claude
Code's request `output_config.effort`, then its assistant lines' `perTurnEffort` and `effort`;
Codex's `turn_context.payload.effort`; Grok Build's assistant `reasoning_effort`. The first field
that states a value decides one agent folder, so two fields of a log cannot make a false `Mixed`. A trial has the
levels of all its folders, at ingestion and in the backfill (STA-1591). The levels go on
the trial as `_ge_reasoning_efforts` and, for a default request, under its digest in
`configuration_observed_efforts` (written only when a level is new). Antigravity states its level
in the model slug (`-high`), which `effort_for_slug` reads, so it needs no log. One function,
`effective_effort` (`services/effective_effort.py`), decides what shows: an explicit request as
sent; a default as the level its run group ran at, `Mixed (a, b)` when the digests one row pools
differ, else `default effort`. A team takes its levels from its stored agents
(`team_levels`, STA-1591), each judged by that agent's own CLI. The runs list, a run's trials and the trial read give `team_levels`
the trial's `_ge_reasoning_efforts` too. When no agent has a level, or one has `default effort`, the levels there that no
agent has show instead: results stored before each agent had its own log's level have it only there.
For leaderboard and board rows, ingest and `ge-ingest backfill-reasoning-efforts` combine the run's
observed seat levels with its logged levels (`observed_team_levels`, STA-1837). A team regrade keeps
the source trial's logged levels even if the trial has no member rows. The backfill checks for missing
levels even when the digest already holds some. It skips unsupported seat levels and `provider_default`.
For CLI-specific choices it uses the observed CLI, falling back to the planned CLI.
[ADR-0063](../adrs/adr-0063-team-evaluations.md)
explains why the digest can show `default effort` where a trial shows a plan.
A harness with no effort of its own (`has_own_effort`: a team, `nop`, `oracle`) claims no default, and a level stored for a
`nop` or `oracle` trial, as when a solution script leaves a trace, does not show. So the runs list
shows `—`, and the trial read names no effort, for a team with nothing known, for a team run whose results are not
stored yet and for a control run. The Reasoning cell of the graded runs table falls back to the evaluated
configuration when a run lists no level, and skips those harnesses there (`NO_OWN_EFFORT` in `web/src/lib/effort-label.ts`).
`reasoning_effort` keeps meaning the request, and every match
(rounds, campaigns, model-group matching, round completion) still reads it; the digest, stored
configuration and `completed_rounds` do not move. For a single agent with no logged level, ingest uses
the provider catalog default frozen in `job_gateway_routes.model_default_reasoning_effort`.
A single-agent regrade first takes the level its source trial logged, then its source job's route default.
Its source trial is `JobSubmission.retry_of_trial_id`, else the one trial of its
`source_agent_job_id` (a job-level grader regrade names no trial), both read through
`reasoning_effort_backfill.source_trial_id`. The backfill reads a source not backfilled yet
before it falls back to the route, so a regrade never stores the route default where its source's
logs name a level. This holds for every API-key, own-key and catalog route.
Only a run whose route states none shows `default effort`, and the completed-runs view's old "Not
recorded" for an unresolved default reads the same. `ge-ingest backfill-reasoning-efforts` reads the existing
default trials a few at a time (`--dry-run`, `--limit`, `--after`, `--concurrency`), stores each
trial's levels (its logs', else its route's, with no file read where its logs stated none or its
harness writes none), fills the digest rows, then marks every stored page that shows a default
effort for a rebuild. Job ingest,
a replay, this command and the worker-start re-key also wake the dataset leaderboards that show a
configuration that gained a level ([live-events.md](live-events.md)). A trial that
already holds levels is not read again; they are copied to its digest. A replay records a trial's
levels under its digest the same way, and both write the trial's row before its digest row, as
ingest does, so no two of them lock the rows in opposite orders. The backfill commits each row
alone, so it never holds a digest row while it waits for a later trial's lock, and a replay,
which commits once, writes every trial's row before any digest row for the same reason.

The run list (`list_runs`, `GET /runs`) leaves out a run whose files an admin
purged (`job_submissions.purged_at`, ticket 455) unless `include_purged=true`.
For this admin bulk purge, the row, trials, rewards and spend are unchanged,
so classification, reward summaries and benchmark totals do not move.
Admin bulk purge admits only failed and cancelled jobs with no graded trial;
these purged runs never held a classified result (`okf/architectures/run-submission.md`).

Owner-selected deletion separately removes the selected terminal run's reward,
criterion and seat-grade rows, including successful runs, while retaining trial identities, spend
and audit tombstones. Active regrades, retained replacement trials, pending
analyses, recoverable group results and public canonical scores prevent deletion; a
retained regrade selected in the same deletion is purged first instead.
Admission and confirmed deletion hold the same retained source job; waiting
admissions recheck purged state before accepting dependent work. See
[owner-selected run deletion](run-submission.md#owner-selected-run-deletion).

Completed-trial analysis readiness, launch, and result lookups load the retained
source job through one loader (`_load_job` in `trial_analysis.py`) that reloads the
row with its credentials and gateway route in a single awaited query, so an expired
identity-map instance never lazy-refreshes under asyncpg (PR 238). Harbor Analyze admits gateway-backed sources through a fresh job route, preserving
platform model identity and re-admitting BYOK credentials. It keeps the agent route
without inheriting judge access. A missing retained model still requires an explicit model.
Readiness reports `credential_required` as launch enforces it: false for `nop` and for a
platform gateway route, true otherwise, including when the artifact or the model is missing.

The control shared by the trial page and the task page's Runs section launches with server defaults and opens
progress, errors, and history inline. A default request returns an active attempt;
terminal attempts permit a new analysis. Explicit conflicting targets keep the API's
existing conflict response. The default target is the last analysis, then the source trial.
History lists attempts newest first and links each original timestamp to its saved
Markdown report. The source trial's visibility applies to listing, detail, and download.
`GET /trials/{trial_id}/analysis` preserves its default 404 when no attempt exists and
returns HTTP 204 only when `empty_if_absent=true` after the visibility check.
Historical JSON reports gain Markdown on first report read; CLI replay invalidates the
Markdown reference if its public report changes. Harbor Analyze remains separate from GE Analyze.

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
`bundle_root/trial-artifacts` cache serves them and nothing is materialised on the API
host. A CLI import stages its copy under `bundle_root/.trial-artifacts-staging` until the
upload and then removes it. Non-content-addressed runner paths keep their local behavior. Imported runs are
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
`errored`, and is idempotent. In the same write it rewrites each scored replacement
graded from such a trial, and the replacements graded from those, as ingest does once
the source failure is stored (`fail_stored_attempt` in `replacement_failure.py`, #2524). The walk passes through a
replacement with no score, and stores the source's failure on each one not yet failed,
since ingest of a retry reads that failure up the whole chain (#2563); one already
failed with no score keeps its own failure, and its replacements take that failure when
it is an agent failure, as ingest of a retry reads its own source's stored agent failure
before the root's. A replacement whose job has a provenance decision
(`has_provenance_decision`, as `retry_grading_job` stores on Batch replacements) is
different: ingest reads the agent trial that decision verified, or a grader trial
linked to it in the same job (`recorded_source_failures`), and never the trial it
retried. So the walk passes such a replacement the failing trial's own failure only
when that trial is the verified agent. Otherwise it passes the failure stored on the
verified agent, read the same way, so a rewalk scoped to a later job still fails that
job's retries. A failure stored on a grader trial in between leaves a replacement scored
when its agent holds none. When that agent holds no agent failure, ingest falls back to
the retry chain's root (`resolve_regrade_roots`). `retry_grading_job` takes each retry's
`source_agent_job_id` and provenance from the job it regrades, so every retry in a chain
names the same source job and provenance as the chain's first retry. For a root with a
source job, the fallback reads the root's source failure through that same verified
agent. For a root with none, the first retry names the root's own job and trial, and the
fallback reads that trial's payload directly. Either way it is the agent the walk
compared, so the walk needs no other rule. Without a decision, a retry is reached through the trial it
retried, and the source job is read directly only for a job with no
`retry_of_trial_id`, or for a retry that ingest wrote over the trial it retried, which
`resolve_regrade_roots` reads as its own root. This applies on every lane (`docker`, `gke`, `gcpbatch`):
neither the page query nor the replacement query reads the lane. Only an agent failure is passed on, so the
grader-refusal backfill's verifier failure leaves replacements scored. A replacement whose
provenance names no trial is rewritten only when its source job ran one trial, the case
ingest reads, and a trial rewritten this way is not classified again later in the same
page. A trial stored with no job is no job's source, so only its own retries are
rewritten. The report lists the replacements (`replacement: <id>`), and `--dry-run`
lists the same ones, read without writing, so a pass scoped by `--job-id` still names
the trials it would rewrite in other jobs. A dry run treats each trial it has already
listed in the run as apply leaves it: failed, with no score. Its walk passes through
such a trial as apply's does, so a retry whose id sorts before its source's and that
fails on its own grader still leads to its scored retries. When the walk reads a
verified agent's stored failure, a dry run skips the trials the graded-timeout pass gives
their grade back to, the agent's own trial or its linked Batch grader, since apply has
cleared those failures by then. That pass is not paged by `--limit`, so the skipped
trials go to the database as one array bind, never one parameter each. The walk reads
that agent only for a replacement it could still fail. `--include-stored-failures` also selects, in the same pages, each trial an
earlier pass already failed on the agent, and fails only the replacements its walk
yields, so a rerun is idempotent. It reaches replacements an earlier pass left scored:
passes before #2539 failed no replacement, and #2539's walk stopped at a replacement
with no score. Those trials are not classified again and never reach the graded-timeout
pass. `--include-graded-timeouts`' rescore of failed graded agent errors still selects
failed trials by job, with or without this flag, and a trial it rescores (or would, in
a dry run) is not walked, since its stored failure is gone after apply. Under READ COMMITTED a replacement
whose ingest read its source before that write committed, and stored its score after,
would stay scored, so each side asks for a recheck once its own commit lands (#2534;
`replacement_recheck.py`, started by a `db/session.py` listener after the outermost
commit). Ingest rereads its source's failure with the same read (`_recheck_replacement`),
and `fail_stored_attempt` re-searches for replacements scored since (`recheck_replacements`),
each failed through `_fail_one_attempt`. With t1, t2 the two commits and r1 > t1, r2 > t2
their rechecks, both missing needs r1 < t2 and r2 < t1, which no order allows, so no lock
is taken. Live ingest of a source's own agent failure writes it like the backfills do,
on every lane (`docker`, `gke`, `gcpbatch`), since ingest and the backfills share the walk.
After its upsert it calls `fail_replacements_of`, the walk `fail_stored_attempt` also
calls, and asks the same recheck once it commits. When that walk failed a replacement it
also asks for `ask_demotion` on the jobs it touched, so a job whose last counted attempt
it failed ends failed as after a backfill. The writers of a source's failure are
therefore ingest and the backfills, and a replacement's score is written by its own
ingest. A failure that is not the agent's walks nothing. `_fail_one_attempt` sets only
the two keys it owns, `_ge_attempt_outcome` and `_ge_attempt_failure`, in one UPDATE
(`patch_payload` in `payload_patch.py`), so a key another writer committed after the walk
read the row survives. For a replacement the UPDATE also requires both keys to hold what
the walk read. A replacement that stored its own failure meanwhile keeps that failure, its
rewards and its other keys, and is left out of the report's `replaced` and of the jobs
the command demotes; the writer that failed it demotes its own. The walk goes
no deeper below it and asks the source's recheck, a `--include-stored-failures` rewalk
included: the replacements under it take its own stored agent failure, from its own walk
or that recheck, or the source's when its failure is not the agent's. The source trial's own stamp has no such condition:
the backfill stamps only a trial with no outcome yet, and a `--include-stored-failures` rewalk stamps no source, it walks
the replacements of one already stamped. An ask equal to one already queued in the transaction is queued once, found by a set
of the function and arguments rather than a scan, so a walk that asks and then skips a
replacement runs one recheck and a backfill's thousands of asks cost no comparisons
between them. A recheck that fails a replacement
asks again for the walk below it, which the same background task runs once that commit
lands, so the backfill command's drain waits for the whole chain before it exits. Each
recheck that fails a replacement also asks for `demote_failed_jobs` on the jobs it
touched (`ask_demotion` in `replacement_failure.py`, run after that recheck's commit like
every other caller's demotion), so a job whose every other attempt had already failed,
once a recheck fails its last counted one, ends failed with no further command; a stored
attempt with no failure record and no exception keeps it succeeded. The command prints its report before that drain, so the
report lists the replacements its own walk failed and not a recheck's. A process
that stops between a commit and its recheck, by a crash or by `stop_beside` cancelling
it at a graceful shutdown, or a recheck that raises (logged as `post-commit <callback>
failed: <error class>`, for example `post-commit recheck_replacements failed` or
`post-commit _demote_jobs failed`, with the error's class only, since a database error
repeats its bound values, while the command still exits 0), loses that recheck. The other side's
recheck repairs the replacement only if it sees the commit, so when the lost one was
the one that would have, the replacement stays scored until
`--include-stored-failures` is rerun; no timer repairs it. A lost `_demote_jobs` is a
different loss: the replacement is already failed and committed, and the job it belongs to
stays succeeded. Pages are keyed on `trial_id`: a bounded run
prints the `--after` cursor for the next page, because scored trials never
gain the outcome key and would otherwise pin `--limit` to the same first page.
It was run once for the d29caaad group that motivated the ticket.

A replacement keeps its source's agent failure text only for the user who submitted the
agent run. Anyone else's replacement of it, such as a judge another user added to a
visible run group, stores the code and phase and no message (bar a counted exception's
type name, below), on every lane (`docker`, `gke`, `gcpbatch`). The message is Harbor's exception text, which can name the
submitter's paths or a command's output, and the source's own trial page and stream
already blank it for a non-owner (`trial_read`, `_attempt_failure`), so the replacement's
owner no longer reads on their own trial what a read of the source hides from them.
`inherited_by` in `replacement_failure.py` is the one rule. The walk (live ingest of the
source's failure, the backfills and `recheck_replacements`) compares each replacement's
submitter with the submitter of the agent run its failure came from, down the chain. It
carries the whole failure and cuts only the copy each replacement stores, so a replacement
of the submitter's own below another user's still shows the text. A rewalk scoped below a
verified agent reads that submitter from the agent's job, since a Batch grader trial that
only links the agent's id has no trial row under it. A
replacement's own ingest and its own recheck (`_recheck_replacement`) call
`inherited_from_source`, which compares its submitter with the one who submitted the
agent run it grades: its retry chain's root, else its source job's. The rule leaves the
platform's own `source_agent_outcome_unknown` text ("grade withheld") alone: it is no
exception text, and the errored reward's `error` column holds it. Another user's
replacement of an exception whose reward Harbor counts (`GRADED_AGENT_ERROR_TYPES`, a
refusal before issue 1863) keeps the exception's type name alone, with none of the text
after it: `--include-graded-timeouts` selects a failed attempt by that type
(`_rescore_failed_graded_agent_errors`, `_graded_failure_record`), and
`_promote_graded_jobs` accepts a job error that opens with it, or that is the type alone
where an attempt's stored message opens with it (`_repeats_failure`).
A job's `last_error` is unchanged and public as above, so a replacement job already
failed keeps the text it stored. Migration `5d2c8e1a7b94` cuts the message from stored
grading-only agent failures whose submitter did not submit the agent run to that type
name when it is a counted one, else removes it, except the `source_agent_outcome_unknown`
code, one UPDATE per key-ordered batch; a test runs the repair over a migrated row.
A retry's own ingest below another user's replacement reads the failure from its retry
root when the parent's stored copy equals that failure as a replacement cuts it
(`_regrade_source_failure`), and a walk that starts below such a replacement reads the
whole failure and the agent run's submitter from the same root (`_walk_origin`, `uncut`),
so the submitter of the agent run keeps the text on a nested retry, unless a trial between
them failed in the agent on a text of its own (`RegradeRoot.between` holds each such trial's
recorded agent failure, never the trial row, and none for a verifier failure): the copy is then
that trial's cut failure, and neither path reads the root's text. A retry whose job
carries a provenance decision reads no stored copy: `_regrade_source_failure` takes the
failure from the decision (`provenance_failure`) or from the proven source trial's own
record (`recorded_source_failures`), else the lineage root's own source failure
(`root.source_failure`), and compares no failure between them (`resolve_regrade_roots`
still reads those trials on the way to the root). The test is equality
with the cut form, so an independent failure with the same fields and no text of its own
reads the same; it has no text to lose, and the owner reads the text of the run it
submitted. Migration `9e4b7a1c3d62` gives that text back to the retries stored cut before
that read: each retry of the root agent run whose submitter also submitted it, with the
root's failure code, phase and `retryable` flag (a missing flag reads false) and a message
exactly the root's text as a replacement cuts it (its counted type name, else none; a
retry with no text under a root whose text opens with a counted type holds a failure of
its own and keeps none), one UPDATE per key-ordered batch, unless a trial between them
failed in the agent on a text of its own (its retry's copy is that failure's; a verifier
failure does not count, as in `uncut`). A retry below a source-only regrade is not restored: its text sits on its
source job's agent trial, which the runtime finds through the provenance
decision or, for an older row with none, the source job's trial payloads
(`resolve_regrade_roots`), and the migration reads neither. A source-only root whose source
passed holds a failure of its own (`RegradeRoot.own_failure`, read through `whole_is_own`):
that text is the root submitter's, so the walk and ingest's origin (`_agent_submitter`) take the
root's submitter, and the source job's submitter reads none of it. A source with no stored
trial passes only by the retained agent record, so ingest and its recheck hand
`_agent_submitter` the record the failure was read with; without it the lookup finds the
source's outcome unknown and gives the text to the source job's submitter. When the
retried trial stored an agent failure of its own that is not the root's whole failure,
`_agent_submitter` takes that trial's submitter, as the walk does, so a retry by anyone else stores
its code and phase and no text. `_walk_origin` resolves a
lineage root only for a trial whose job regrades or retries another, and a walk takes the
root's submitter as origin only for the root's failure as a replacement cut it; a failure
the start trial stored itself stays with that trial's submitter. A walk that passes a
replacement already failed on the failure it carries, cut, treats that copy as the carried
failure, so a scored retry below it by the agent run's submitter still gets the text; a
stored failure of any other text stays with the replacement's submitter. The walk goes
from a source to a source-only regrade and on to its retries, and reads each retry as
stored against its lineage root: admission has stored no retry that points at another
retry since #397 (2026-09-15), and production held none on 2026-11-23.

The replacement, owner-restore and trial-refusal migration tests seed rows using
tables reflected at the revision under test. Fixtures supply required values
that have no database default. The shared insert rejects fixture values that
name columns absent at that revision.

Every other writer of a stored trial or job `harbor_payload` patches it by key the same
way, in one UPDATE (`patch_payload`, which takes a `Trial` or a `Job`; `patched` for an
update that also sets other columns): the graded-error and failed-attempt rescore
passes, the score-reason stamp, the soft-refusal repair (which clears the keys it
replaces and sets the ones its rewrite owns), the retained-metrics and reasoning-effort
backfills, the receipt replay, the CLI import's job totals and the job's retained
metrics. A key another writer commits after the writer read the row survives, and the
row carries the stored payload afterwards. The named exceptions are ingest's two
upserts, which store the document they were given, the dataset rows' manifests, and the
response objects that copy a payload; `test_payload_writers_are_key_patches.py` fails
for a new write outside that list. It counts each write, so a second write in a listed
function needs its own row, and finds an update keyed by the column or by the string
`harbor_payload` as well as an attribute assignment.

`--include-score-reasons` also labels a stored refusal `refusal` when ingest would:
no reason yet, evidence that counts, `refusal_scored_zero` on the stored Harbor result,
and a stored primary `reward` row scored 0 with no errored row (`_stored_refusal_zero`,
`_stored_refusal_clause` in `attempt_outcome_backfill.py`). It reads no retained
evidence. A split Batch refusal recorded only in the agent VM's record is not in the
stored result, so this pass does not see it. The CLI prints `refusal=` beside `no_answer=`.

`--include-grader-refusals` (issue 1545) also fails stored attempts whose grader
said it did not score (`backfill_grader_refusals` in
`verifier_details_backfill.py`). A trial with no attempt outcome and an errored
criterion row is a candidate; its retained grader files, read through the
details registry and re-attested as the criteria backfill reads them, decide.
A refusal it reclassifies gets the same rewrite live ingest does
(`fail_stored_attempt`): errored `agent_failed` rewards, the failure on the
payload, criterion rows cleared, and the message scrubbed as ingest scrubs it. The
reason is first masked with the run's exact credential scrubber, which the command's
resolver builds from the secret store; a run whose scrubber cannot be built is
reported failed like any trial whose files cannot be read. It
re-reads each trial under a row lock before writing and keeps an outcome another
writer set meanwhile. Each trial commits on its own, dry run included, so no lock
is held across the next trial's tree read. An error on a later trial leaves earlier
repairs committed. A trial in a protected run, or whose evidence is unattested and
not a regrade, is skipped: its retained files are never read, as in the criteria
backfill, so it is neither reclassified nor named. Any other trial whose grader files
cannot be read (no retained tree, a tree that no longer attests, or no readable
details in it), or whose read or write raised, is named (`grader_refusal_failed`)
and is not counted as reclassified. The command then exits 1 before the other passes,
since that trial may still be a refusal. Rerunning the command resumes the pass; a
trial whose files are gone stays named, so a rerun is scoped around it with
`--job-id`. Task trees come from the bundle root or object storage, as
for the criteria backfill. It runs before the other passes, so
`--include-graded-timeouts` never promotes a job on a refused grade, and it names
every trial it fails. A dry run runs the other passes with the refusals applied
in a savepoint it then rolls back (`preview_grader_refusals`), so it prints what
the applied run does. The savepoint locks the refused trials' jobs before the
trials, in the order live ingest takes them, so a dry run cannot deadlock with ingest
of the same job. It reads every candidate, so `--limit` and `--after`
beside it are refused; scope it with `--job-id`. A run-status-only refusal with no
crashed check is never a candidate (none were stored on 2026-11-13). It writes only
on a run without `--dry-run`, and has not been run on production.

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
visible; a no-answer zero counts as a completed grade only when the agent produced
output tokens, in the trial's total, in any step's `agent_result` or in a team trial's known output.

The benchmark detail header has a back arrow to the Library before its plain breadcrumb.
The benchmark detail page labels its second task-taxonomy axis Capability in
the facet group and task table. This display change leaves completed-grade
selection and run projections unchanged.

The benchmark detail page shows the publication's licence as a header chip
when one is recorded, and its provenance block reads `licence: not recorded`
when the stored value is `UNKNOWN`; the benchmark-library card still shows a
licence chip only for a recorded one. This is publication metadata
(`okf/architectures/dataset-loading-pipeline.md`): completed-grade selection
and run projections are unchanged. Since STA-1293 (2026-12-22) a long unbroken value in that
block wraps and the task table scrolls sideways in its own frame, so neither widens the page on a
phone.

The benchmark page's **Leaderboard** tab (`benchmark-leaderboard.tsx`, moved off the library card
2026-12-02, STA-290) renders only the strict community leaderboard, which admits complete-publication rounds with a
comparable persisted configuration identity. Each row averages one primary
score per task for one completed round; later complete rounds retain their own
ordinal. A round that counts tasks from an older task version says so in its Evidence
cell, and the incomplete-round panel names the count and each missing task's version. The tab also identifies the earliest reachable comparable
incomplete round among those with the greatest task coverage, whoever ran it, links every
public task it still needs, and lets the viewer navigate to each less-complete
reachable round. Individual
completed graded runs remain on the benchmark detail page's Runs tab and do not turn the
leaderboard into an activity feed.

The Tasks view can expand every task on the visible membership page at once.
It keeps the **Show all graded runs** control beside the task table while the
run launcher is open, so selecting tasks does not hide the bulk result view.
The launcher mounts on the first task selection and then stays mounted, hidden
while no task is selected, so unselecting every task keeps its harness, credential
and model picks (keyed by benchmark and user). Since 2026-11-11 a reload in the same
browser tab reopens those picks too (`web/src/lib/launch-draft.ts`).
Since 2026-11-30 (STA-300) each expanded task reads its own task family from the
replica through Zero's `runs.byFamily`, whether opened individually or through
Show all, one query per expanded family. Since 2026-12-21 (STA-1128) bulk
expansions opened through **Show all graded runs** defer mounting their
subscription, REST fallback and table in `web/src/components/task-graded-runs.tsx`
until their expansion shell enters within 200px of the viewport
(`IntersectionObserver`) or receives keyboard focus (carrying focus across
delayed loading onto the scroll region without stealing it back if moved), while
individually toggled tasks and browsers without `IntersectionObserver` load
immediately. The family's whole unpurged history
syncs (at most 64 runs on production that day), so an expansion pages nothing,
has no Next/Previous controls and no loaded-rows label, and the browser folds
every row's eligible outcome parts into the per-configuration totals and grade
counts the batch route computed, pass@k from Harbor's ladder included
(`web/src/data/run-family-totals.ts`). An expanded visible task stays open if
its graded count drops to zero: the read no longer depends on that count.
Since 2026-12-22 (STA-1077) a task opens when it has a graded trial or a listed run
(`opensGradedRuns`), so an owner's ungraded import can be reached. Where
no replica will answer (signed out, or absent or silent past its deadline), the
expansion falls back to `POST /runs/by-tasks` for that task and keeps the
route's shape there: the same visibility and completed-grade
predicate over every version sharing its `org/name` (2026-10-12), one look-ahead
`has_more` row, up to 20 rows per task reduced to keep a shared read within
2,500 rows, completion eligibility materialized once across the requested tasks
before their per-task limits, and an `offset` within PostgreSQL bigint range
with no exact total count. Since 2026-11-30 (STA-94) the route holds no
per-principal or process-wide slot and no deadline: they carried no dated
incident (Code rule 12), and the ten-second deadline returned `503` for reads
that complete. Each expanded task has its own keyboard-accessible scroll
region, sized to its header and first four measured rows, with sticky column
headers. A revoked grant shows `Graded runs unavailable.` and reads no REST, as
the Runs list's revoked window does. A run whose stored row has not landed yet joins
the family when it does, as every Zero run list waits for its row, and the expansion
reads no REST for it. Both readers exclude purged jobs from configuration totals,
including for admins. A fallback continuation shares requests of at most 125 tasks at
matching offsets, drained serially within the expanded view; loaded rows remain
available when scrolling upward, and a failed continuation keeps those rows
visible with a retry action. Refreshes retain the scroll viewport, and a
Zero-fed expansion re-reads nothing, since its rows arrive live. Expansion
changes presentation only; it does not select tasks, create runs, or combine
grades across tasks. Each row renders its persisted evaluation
configuration, including reasoning effort, and labels unresolved historical
identity rather than inferring it from the current catalog. Run and leaderboard
responses derive their configuration digests from only the fields each response
publishes; persisted environment and judge-provider values cannot be recovered
from the public digest, and hidden-only variants collapse to one public identity.

Inline trial history uses one table header and the existing outer
four-row viewport. A collapsed summary shows the highest graded trial's tokens and
cost, breaking score ties by trial ID, without falling back to job aggregates.
The best trial summary loads while collapsed; missing evidence stays unavailable.
The Reward column, and the task page's run outcome, show the grade and are green only
when the run is solved (`RunRead.solved`, `TrialRead.solved`): a DeepSWE run passing 59
of 60 fail-to-pass tests reads 0.98 in amber. Bundled corpus runs carry no `solved` and
are green at full marks.
Parent rows show pass@1 through pass@n over unique graded trials (a solved trial is
success: the task's pass dimension reaches 1, `reward` by default), with two-decimal percentages. Tables with more than ten rates show ten
columns at a time; Previous/Next pass rates controls reach every k, including n.
The visible rate window clamps when loaded history shrinks. Partial-history labels
apply only to rows grouped by task version and one resolved configuration while
older pages remain; standalone jobs keep their complete-history labels.
Null grades are excluded; unsupported k shows a dash.
Each child uses one spanning dash cell for the parent-only pass rates, keeping
expanded cell counts linear. Loaded-cohort estimates follow the pinned Harbor
formula; they do not replace retained per-job metrics.
The Trials count and chevron expand one sibling row per unique retained trial,
with the same columns, a contrasting background and an indented left border.
Each group opens independently and keeps its count while open. An expanded singleton
remains collapsible after the last history page arrives. Configuration
and task-version grouping keeps its stable identity as older jobs load serially.
Children link to their own trial and show its grade, timing, model, harness,
reasoning and usage; task metadata remains the owning run's.
Grouped histories place each job's menu on its first trial row; single-job histories
keep the menu on the summary. Ownership rules still apply, and no trial deletion
action is synthesized.

Ordinary run reads retain the trial IDs and set `trial_summaries_deferred` without
hydrating individual details. Displaying the best trial or expanding a group requests
lightweight retained evidence from `POST /runs/trial-summaries`, at most 100 IDs per
request, serially across tables sharing the query cache. A table reads summaries for its
first four group rows (their best trials and any expanded trials) before the remaining
deferred summaries. Queued reads batch only within one viewer; cancelling one caller
leaves other subscribers active.
Within each table, best-trial IDs precede expansion-only IDs.
The endpoint applies job visibility and authoritative-trial visibility on every lane.
It omits trials of purged jobs for every caller, including admins and operators
(`Role.ADMIN` and `Role.DEV`).
For signed-in non-admin callers (`read_trial_summaries` in `services/api/src/ge_api/services/runs.py`),
Stage 1 checks `Trial.trial_id = ANY(trial_ids)`, `JobSubmission.kind = 'harbor_run'`,
`JobSubmission.purged_at IS NULL`, `authoritative_trial(Trial)`, and `trial_evidence_allowed(principal)`,
and outer-joins `Trial` and `JobSubmission` only where `_direct_trial_summary_grant` holds
(own trial or `public_task_trial_clause()` paired with own job or `job.task_id = Trial.task_id`
on `public_task_trial_clause()`, or direct `RunGroupJob` membership in a `shared_group(principal)`).
If any eligible row yields a null `trial_id` sentinel (unresolved replacement slots, lineage retries,
organization-only runs, or unauthorized private trials), `read_trial_summaries` discards Stage 1
and runs one whole-batch fallback anchoring `job_visible_to` and `trial_visible_to` to a
`candidate_summary_jobs` CTE alongside `authoritative_trial(Trial)`. Since STA-1351 that anchor limits
every membership set the fallback builds to the requested trials' jobs: `shared_job`'s direct shared
runs, the shared runs its lineage walk is checked against, and `organization_run`'s runs. Before, each
request listed every run the reader could open. An admin or a visitor gets one statement with no lineage,
and an empty batch sends none.
Each statement is built once per kind of reader (`viewer_statement` in `run_group_visibility.py`) and every
call binds its own reader id and trial ids (`viewer_id`, `trial_ids`), so no request rebuilds the SQL.
Each summary also carries `imported`, the facts its run row carries for an import; it is null
for a hosted trial.
Loaded details remain visible during later chunks or errors; collapsing cancels
pending expanded-only requests while retaining the best-trial request; reopening
reuses details cached for that viewer.
Restricted trial IDs retain the existing ID-only contract;
their summaries and rewards are withheld. A child without a summary says
"Trial details unavailable" and shows no trial link or individual grade, including
responses without summaries. Deferred rows say "Loading trial details…" until checked;
failed reads offer Retry instead of treating pending evidence as unavailable.
Trial details and run totals share measured-cost authority: positive historical
costs are recorded, while zero is recorded only from explicit ATIF final metrics.
A trial's cost-authority change queues its family's score drain and listing pass, even
when its numeric cost and token counts stay the same; a no-op update queues nothing.
Run totals read that cost for all their jobs at once (`retained_trial_cost_totals`),
and read those jobs' void trials (`void_trials_by_job`) and the regrades that replaced
them (`regraded_no_answers`, `regraded_unrecorded`) the same way, each with its ids as
one array parameter, so a run group with more jobs than asyncpg's 32767-parameter
limit still totals.
`ge-ingest pricing-backfill --agent antigravity-cli|gemini-cli` gives an uncosted trial with
stored tokens the cost its Harbor adapter's `aggregate_cost_usd` computes today, labelled
`harbor_context`, and records it in the trial's usage summary the way ingestion does
(`with_measured_trial_cost`), so leaderboards and Run scores read the same cost; a rerun
stamps summaries of trials it priced earlier, and `--limit` caps repairs and pricing together.
A model LiteLLM does not list stays unknown.
Missing individual usage stays unknown:
job totals are never allocated to trial rows or best-trial summaries. Historical
promoted trial counters remain visible when no retained trajectory projection
exists. Rows without trial IDs retain their job usage. Token totals sum input plus
output once, preserve partial coverage, and do not add cached or reasoning tokens again.
Standard and custom benchmark task memberships add `graded_trial_count` beside
the unchanged job `run_count`; task toggles label that explicit count as graded
trials. The run count takes the runs a graded read admits (the table under "Imported
attempts") and the trial count their counted trials, leaving out superseded and
caller-invisible trial evidence.

`completed_graded_run()` in `trial_policy.py` decides dataset `scored_run_count`.
Membership `run_count` and opt-in `/runs?graded_only=true` also admit the viewer's own
imports ("Imported attempts", below).
All three, and the `POST /runs/by-tasks` list, also leave out a run that a later
succeeded run replaced and any regrade of it, on every lane (`agent_receipts.replaced_by_retry`).
That rule lives in `replaces_its_ancestors`, and `family_round_rows` reads it too, so a
member's counts, its graded-runs list and its rounds name the same runs. The full Runs list
without `graded_only` still shows those runs.
`replaced_by_retry` reads the superseded ids through `SELECT DISTINCT`, which Postgres
estimates at 200 rows, so it hashes them once. The recursive closure's own estimate can run
about 40 times too high, and past `hash_mem` each run used to rescan every superseded id: on one
database with 23,763 runs and 8,913 superseded, the filter took 18.7 s that way and 31 ms
hashed. `test_replaced_by_retry_plan.py` (deleted in STA-107) fails if that scan repeats.
The generated OpenAPI contract exposes this optional filter with a default of
`false`, preserving the all-status Runs API for existing callers.
For a hosted run it requires a succeeded Harbor job holding at least one counted authoritative
trial (`counted_trial`); a sibling that failed, such as an environment that did not
build, voids only itself, and the leaderboard, membership trial count and public-score
check each test `counted_trial` per trial (2026-10-25). The count of all persisted
trials must also match Harbor's positive `n_total_trials`, so unreadable or
quarantined results cannot disappear from the completeness check. Superseded trials
count toward this inventory but are excluded from displayed grades. A counted trial
has finished, carries eligible grade provenance, has no exception or failed
classification, is not a no-answer without agent output tokens, and carries an explicit
scored primary `reward` with no errored reward dimensions. The worker's budget-zero
promotion and the attempt-outcome backfill repair job status: a job needs full
inventory, a counted trial and not every attempt failed; the earlier rule, that every
authoritative trial counted, no longer applies to either. Filtering precedes
pagination and composes with the existing caller visibility policy. Missing
historical evidence is not inferred from a numeric zero or rewritten here.

Eligible grade provenance is one predicate, `counted_evidence` in
`services/api/src/ge_api/services/trial_policy.py`. Since 2026-10-19 a trial's
grade counts whatever its attestation stamp says: `host_attested`,
`batch_attested`, `legacy_unverified`, `invalid` with any reason, and a trial with
no stamp all count. Only `absent` (a cancelled trial) is left out. The stamp is
still recorded at ingest and the Grades panel still marks invalid evidence, but it
no longer hides a run from the graded-runs table, the task and benchmark run
counts, the leaderboards or run-group cohorts, on any lane. `timeout_grade_evidence`
applies the same rule to a graded agent error. The principal removed the gate
after every GCP Batch regrade was stamped `invalid / batch_phase_not_succeeded`
(its handle carries a stand-in agent record with no Batch state), which hid the
regrade and, because it replaced the original, the whole run. Analysis projections
stay attached to their source trial and are not counted as separate benchmark task
grades.

A run-group cohort admits a group only when each job has a finished, complete
grade (`complete_grade`: a scored primary `reward` and no errored dimension) for
every slot it still serves, so an incomplete Batch grader keeps its group out now
that the stamp does not (2026-10-19). Trials carry no slot, so the check counts a
job's graded trials against its current slots: a retried slot's superseded trial
does not bar the group, even when that source job failed. A finished group
that leaves any current slot without a complete grade is in no cohort, on any lane:
`GET /run-groups/{id}/cohort` answers 409 with "Not comparable: every run must
finish with a graded result." by default. With `include_ineligible=true`, it
instead answers 200 with that sentence in `ineligible_reason`; the runs table
requests this form and shows the sentence as plain text (2026-12-13). A group
without a frozen fingerprint receives its own existing reason by the same rules.

A cohort lists only groups its viewer may read, on every lane. A dataset group's
cohort pools every account's groups that are not owner-only, for its submitter or an
operator; a teammate who opens it gets only the groups they can read
([Billing organizations](organizations.md), Runs members see). A custom benchmark
group's cohort holds the viewer's own groups, those `shared_group` admits (the
viewer owns the benchmark, holds a share of it, or it is published) and those their
shared organization opens to them (`organization_group`). The viewer's own
groups, owner-only ones included, stay in it whether the viewer opens one of them or
another account's shared group. When the viewer's last path to a benchmark closes (it
is unpublished and they hold no share, or their share is revoked while it is
unpublished), other accounts' groups leave the viewer's cohort, as they leave the group
list, and opening another account's group there returns 404 (`read_run_group_cohort`,
issue 1830, 2026-11-14). An admin's cohort is unchanged.

What each lane stamps, and why the rule changed on 2026-10-06. GCP Batch earns
`batch_attested` from `batch_evidence.inspect_batch_runs`. The Docker lane runs
through `LocalHarborRunner`, and `host_attested` needs `run-binding.json`,
`reference-envelope.json` and `end-observation.json` in the run's state folder.
The END reader verifies each observed reward file's exact bytes against `raw_sha256`
before JSON parsing, then checks the existing HMAC with reserved fields excluded.
A missing or malformed digest gives `observation_failed`. A digest mismatch gives
`artifact_hmac_mismatch`.
No production code writes those files, only the test stager, so every platform
trial on the Docker lane is stamped `invalid / verifier_isolation_unproven`.
Until 2026-10-06 that stamp hid every such run from the benchmark's graded-runs
table, the task and benchmark run counts, the leaderboard and run-group cohorts,
while the Runs page still listed it. The principal's rule is that a finished,
graded run counts wherever it ran, so these runs now appear in all of those
places, including runs ingested before the change (the predicate reads the
stored stamp at query time). Run-group comparison (`receipt_eligible` in
`run_groups.py`) uses `counted_evidence` plus a finished, complete grade per
trial (2026-10-19, above).

Ingest reads a Docker-lane trial's verifier files in two cases (2026-10-06).
One: the shim's rotation receipt in the run's state folder shows the verifier
folder was replaced before grading (`_rotated_before_grading` in
`ge_core/harbor/evidence.py`), which is what makes the files in it the grader's
own. This holds only for a run with no attestation state at all (no
`run-binding.json`, `reference-envelope.json` or `end-observation.json`), which is
every Docker-lane run today; a run whose attestation state exists but is damaged
keeps its refusal and is not read. Two: the task shares its verifier with the agent on purpose
(`verifier_environment_mode` is `shared`), so no isolation was owed
(`_reads_verifier_files` in `services/api/src/ge_api/services/results.py`). Such a
trial gets its criterion rows, errored reward dimensions, transcript projection
and the `no_answer` label like any other. A zero means the answer was judged
wrong: a Docker-lane run whose judge never scored is labelled `no_answer` and counts
as 0 only after agent output, as on GCP Batch. A separate-verifier trial with no
rotation receipt still counts, but its verifier files are not read, because an
agent could have written them; its zero carries no label. Every other `invalid`
reason and `absent` stay aggregate-only. Rows ingested before this change keep
what they stored then: five Docker-lane zeros from August and September 2026
carry no label and their files are gone, so nothing can say whether their judge ran.

A read-only check on 2026-09-07 found 164 imported task attempts (158 succeeded,
6 failed) and 164 attached analyses. The revised predicate admits all 158
successful task imports, versus zero before the change, with no data rewrite.

The dedicated Runs views keep their all-status activity and diagnostics.
On every execution lane the individual Runs table shows `error` for failed runs,
including historical failures carrying a numeric reward. Where no preference label or
imported points take precedence, a successful run without an overall reward shows
`Dimension scores available` when a visible authoritative `team-harness` trial has
`grade_status=complete`, at least one dimension, no `reward` entry and every dimension
named and scored with a non-null value, including zero. Otherwise a missing reward
reads `not graded`.

The new filter defaults off, and no launch, retry, ingest, or stored result behavior
changes. Python integration tests exercise the shared predicate and counts;
web tests exercise individual rows, zero grades, links, and paging.

A read-only check of the ticket's Apex Agents task found three historical zero
scores: one `batch_attested` result with seven criterion grades and two
`invalid` results carrying `verifier_isolation_unproven`. Since 2026-10-19 all
three are eligible, as are unstamped and `legacy_unverified` rows; only a
cancelled (`absent`) trial is left out (`counted_evidence`).

While the benchmark Tasks view is visible, membership grade counts and the open
graded-results pages re-read when the viewer's runs finish or go (a `user_runs:` live event), and,
while scores are being stored, when that drain lands (`scores`), including initially empty
results. This opt-in listening stops while Tasks is hidden or unmounted; hidden history
also pauses older-page refresh and continuation reads. Taxonomy, corpus and other
benchmark queries do not listen. The shared Runs hook listens to the viewer's runs and to
each listed run still moving, for every caller; since 2026-11-06, while Zero carries the
listed runs' status, a moving run is heard only when its stage moves (`job_stage:`,
`okf/architectures/live-events.md`). A page REST reads sorted by reward, a search or a list, also hears the
stage of each finished run it lists (2026-11-17), since a regrade rewrites a finished run's reward.

Dates on these views are shown in the viewer's own time zone with the zone named
(`2026-10-06 13:20 EDT`): the graded-runs table's "Date ran", the Runs table's
"Submitted", the run-activity start, and the benchmark page's published and
round-completed dates. One formatter family in `web/src/lib/utils.ts`
(`formatViewerTimestamp`, `formatViewerDate`, `formatViewerTime`) renders them;
the graded-runs table forced UTC until 2026-10-06.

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
the position its failed predecessor could not score. A run group's slot replacement
joins the chain through its `predecessor_job_id` (`agent_receipts._parent_job`), so it
is ordered, counted and superseded the same way. A regrade likewise keeps
the original attempt's submitter and position. Importing older eligible history,
or a retry of an older root, can shift later scored ordinals for everyone, since
rounds are recomputed from currently eligible trials. At each ordinal, only
completed graded trials feed the aggregate. A snapshot is returned only when one
ordinal covers every published task, so a failed run or a private required task
cannot suppress or produce a complete score. Each round lists `contributors`:
the root job's submitter and task count, largest first, named by
`contributor_label` (display name, else "Contributor"; no submitter, including a
removed user, reads "Imported"; never an email or id).

A round is identified by its setup only (principal decisions 2026-10-08 and 2026-11-12).
The stored document still records each trial's judge, credential route, whether its
task continued (`agent_options.continue_until_budget`) and how its image was made
(`environment.source_build`), but `round_identity_digest` hashes it without those four
paths (`evaluation_config.ROUND_EXCLUDED_PATHS`; the leaderboard groups rows on the same
registry through `round_identity_sql`), so tasks graded by different judges, run on an
API key and a sign-in, continued or not, or built from source or pulled, fill one round
on every lane. Migration `e7b2c9d4a1f6` (2026-11-12) merged the rows one setup held per
continuation setting and image kind: production's 189 stored identities became 169, and
13 tasks that had run under both image kinds count both runs as attempts of one row.
A trial the old worker ingests between migrate and deploy is re-keyed at the next job
worker start (`completed_rounds.rekey_recent_trials`), which also moves a campaign that took that
trial's old digest, so a completion still sees the campaign's claims, and logs the
trial's own effort levels under its new digest, so a default-effort row keeps its label.
A new path is one registry row and a migration calling
`services/api/migrations/round_identity_rekey.py`, which re-keys trials, outcomes,
completed rounds, campaigns and observed-effort rows;
migrations `a7d2c9e4b1f3` (the judge) and `b8e4f1a7c3d6` (the route, 2026-10-30, which also
moves `trial_outcomes`) re-keyed every stored trial digest and
`completed_rounds.config_digest`, dropping a later round that collided with an earlier
one at the same position for the sweep to register again. An old worker keeps ingesting
until the deploy lands, so every job worker, of every scope, re-keys once as it starts the
trials finished in the last day whose digest differs from `round_identity_digest` of
their document (2026-11-27; before then each five-minute `round-registry` pass did).
Before that pass, the schema check refuses a process whose code predates the database's
migrations, so the pass always runs the current rule. Compose stops each old container
before its replacement starts, so the last job worker a release starts re-keys after every
old one stopped. The score worker does not re-key: it keys no trial, and with no score
drain starter its commit would project every moved family under the re-key's lock. Job
workers starting together take turns on the `round-rekey` transaction lock. The re-key's
own update queues the trial's family, whose projection marks its datasets for the sweep.
A writer outside the release (a laptop stack on the shared database) is not covered: the
window counts from each trial's finish, so its stale digests are corrected only when a
job worker starts within a day of that trial finishing. Each
round lists `judges`: every judge that graded its tasks with a trial count, most first;
the public row sums one judge's shares across credential routes it does not show. Finishing a round
with a more lenient judge is the accepted cost of this; the list is how a reader sees it.

The round computation is scope-parameterised (`RoundScope` in `dataset_leaderboard.py`):
`community_scope(dataset_id)` is everything above (the dataset's tasks, the public-task
clause, the `community` pool). It is version-based (2026-10-12): a trial fills a dataset
task when its own indexed task row (`Trial.task_id` with `Trial.task_digest` equal to that
row's digest) is a version of the member's `org/name` that is not newer than the version the
dataset pins, so a republish with changed bytes keeps earlier runs. A fork whose runs an admin
returned counts as a version of its parent (`run_family`; "Returning a fork's runs" in
`okf/datasets/custom-benchmarks.md`). A run attached by name
carries bytes no task row names, has no version to show, and stays off. Rounds number runs
per task, configuration and task version by time; in round n a task is represented by its
highest-version trial that has an nth run, so a rerun on the newer version replaces the
older-version trial in that round and a round that counted yesterday never renumbers. Each
round row carries `older_version_task_count`, the progress panel the same count and the
version each missing task still needs, and a stored round's members carry `task_version`.
`dataset_run_filter` and the runs list's dataset label take runs of every version up to the
pinned one, and the catalog `scored_run_count` counts them; regrades (`_regradable`) stay
on the exact bytes. `private_group_scope` in
`custom_benchmark_run_scores.py` serves `GET /custom-benchmarks/{id}/rounds` with the
owner's run groups of one custom benchmark (or the signed-in stranger's scope,
`shared_group(None)` plus anchored non-direct trial lineage checks, when the benchmark
is live and published, STA-1036..1039) and the group id as the pool, so a private
round is one group's attempt at one target. The GET tries `checked_stored_rounds`
before scoring live. The public whole-page read shares the stored check
([ADR-0126](../adrs/adr-0126-public-custom-benchmark-rounds.md)).
`eligible_round_trials(scope, ungraded=True)` returns the same scope's errored trials
for the error rate. The aggregate columns shared by both consumers live in
`round_score_columns`; see `okf/datasets/custom-benchmarks.md` for the metrics.

`numbered_stored_trials(scope)` is the numbering step of that query, and
`eligible_round_trials` narrows it to one version per task slot (it takes the numbered
rows as an optional `numbered=` argument, so a caller that also needs them reads them
once). `dataset_rounds(dataset_id, readable)` builds the dataset leaderboard's unpaged
complete, incomplete and total rounds over the full round key (configuration digest,
round pool, round number), with the dataset's member count read in the same statement;
`dataset_leaderboard` pages it, and the completion panel reads the rounds through
`dataset_leaderboard` too (2026-11-23). Since 2026-12-01 (STA-135), both public dataset
leaderboard GET routes read from `stored_dataset_rounds` / `stored_dataset_round_rows`
(`stored_dataset_leaderboard`) instead of calling `dataset_leaderboard`, answering
`building: true` when unbuilt or definition-marked (affecting both REST routes and the
Benchmarks Library view on every lane), and `dataset_leaderboard` stays for the completion
panel action and parity tests; a live `dataset_leaderboard` call still sends four
statements (one when a dataset has no members). Since 2026-12-16 (STA-1019) the live page,
the stored snapshot and the stored rows' `tie_rank` all order complete rounds through
`complete_round_order` (score, then latest completion, digest, pool and number).

Incomplete progress is separate and actionable: every viewer receives the same shared
communal rounds built over public tasks (`public_task_clause()`), with `missing_tasks`
also filtered by `public_task_clause()` on read so a newly private or rejected task never
leaks before the rebuild lands.
An ineligible attempt leaves its task missing instead of hiding the entire
configuration, so a later eligible score can fill that scored-round position. The
response gives the exact number and selected offset of reachable incomplete rounds;
the missing-task total is exact while ids and names use their own bounded page. Its
configuration includes the agent credential-source category, each judge's
credential-source category and optional provider, and the persisted digest a
contributor needs to add to the same round
(principal decision 2026-09-30: route categories are not secret on an open
platform); it never includes a credential identifier or secret. A round whose
document holds Studio load settings shows instead a digest over the fields it publishes
(extra arguments as their fingerprint) and its environment, since the persisted one is over their text; the
persisted digest stays on the server for round completion. Since 2026-09-30
the site shows the leaderboard only to signed-in members (the visitor benchmark
detail is gone), though the API also answers a caller with no credential.

Rows rank by mean primary `reward`, then completion time. They expose model,
provider, model quantization, harness/version, reasoning effort, the round's judges
(selectors, quantization and trial count each), snapshot number, full-lineage
attempt/regrade count, imported-evidence count, and completion time. The library
also renders every admitted agent option and exposes a domain-separated digest of
the public model projection on the row (judges listed, not hashed), so identities
that differ only by a public option field never look identical while omitted
credential and environment categories cannot be tested against the persisted digest. Cost and runtime are summed from the trials that
report them and carry explicit coverage counts, so missing optional telemetry does
not erase a valid score or masquerade as complete metadata. A trial that finished
before it started reports no runtime, in the stored outcome and in the leaderboard
sum alike (`trial_policy.trial_runtime_seconds`; none of the 17,360 timed trials
counted on 2026-12-04 finished before starting). Ranked rows credit
contributors by `contributor_label` only; credentials, funding route, and worker
lane are absent from them. The
benchmark page shows this table in its Leaderboard tab and labels partial
cost/runtime coverage, printing estimated round costs without an `estimated`
word while keeping `pricing_basis` when present (else the covered-task fallback)
in the cell's hover title (`leaderboardRetainedCostLabel` in `benchmark-leaderboard.tsx`,
2026-11-18; since 2026-12-19 completed-runs and Run scores tables print no `estimated` either). `GET /datasets/{id}/leaderboard/snapshot` returns at most
1,000 completed rounds from one statement, with the total and `generated_at`.
The client labels a truncated total. Incomplete-round navigation uses the existing
leaderboard route with `section=progress`; it does not reread completed scores.
The default `section=all` retains the combined paginated response.
Retry metrics and measured trial rows are materialized before joining, so a
nested-loop plan cannot repeat trial index lookups for every receipt aggregate.
Contributor and judge summaries are restricted to the selected rounds. Each row carries `round_id`, null
until the round registry records the round, and the table keys rows on it. Previous and
next controls select among the communal incomplete rounds,
reset the independent missing-task page, and clamp a stale selection after its
round completes. The panel's primary (accent) "Complete this round" action sits
directly under the round's progress line; its confirm takes an "At most N at a time"
cap, pre-filled with the subscription default when the round rides one.
The confirm (2026-10-08) shows the round's model locked, lists each missing task as a
re-run or a regrade, and keeps the round's judge or takes another from the launcher's
judge picker. A round graded by several judges prefers the one that graded most of it
(2026-11-12: `complete_gap` passes `_source_job` the first of the round's judges,
which come most-used first), so a campaign converted from the round usually carries the most
tasks. The preference ranks below funding: `_source_job` takes first the runs the caller can
fund best, and when none of them used that judge it returns the closest one, whose judge the
plan then carries. `GET .../leaderboard/completion` takes that judge as `judge=NAME=value`
selectors and `judge_credential_id` (validated like a launch's `env`; a credential that
is not the caller's live one is a 409) and returns `regrades`: missing tasks whose
caller-owned trial in this configuration recorded an agent result but no complete grade (`complete_grade`), ran the
current task revision of the task's latest version, and keeps evidence `grading_evidence_refusal` accepts. A round on an
older version re-runs that task instead, because a counted regrade grades the latest version and could never fill it (2026-10-31). The
page posts each to `POST /trials/{trial_id}/retry-grading` with the same judge, which
makes the final evidence call and whose refusal is named per task: the API's detail
text, a validation refusal's messages, or the HTTP status when the response carries
neither (`requestErrorDetail`, 2026-10-10). The launched line counts what started,
"Launched N re-runs and M regrades for this round.", leaving refused regrades out,
and says "Nothing launched" when none did; a task whose regrade is already queued or
running is left out of the plan, and a plan with nothing else is refused (2026-10-10).

Completed rounds have stored ids (2026-10-08). The round registry sweep reads rounds
from the same eligible-trial query
(`eligible_round_trials`), so the registry and the page agree on every round. It
registers only the datasets that hold a row in `round_registry_marks` (2026-11-27); a
sweep with no marks reads the marks and nothing else (the one-day re-key moved to worker
start the same day). The score drain writes the marks: for each family
it projects, in the same savepoint as the projection and the queue delete, it marks every
dataset that pins a task of the family or the parent a returned fork in it counts on, so
a graded, regraded, retried or purged run, a task visibility or state change, an
`owner_only` flip and a member added to a dataset (each queues its family by trigger)
reach the registry. A family the drain or the start pass skips as unscored marks the same
way (2026-11-27): a parent that only a returned fork's runs fill holds no trial under its
own name, yet `return_runs`, `undo_return` and `revalidate_returns` queue it. A dataset's
publish writes its own mark after its members flush, because a release that reuses task
rows no run is on queues no family, while the runs of an older version still complete its
round. The worker's start pass marks every dataset with tasks once (marks of workers
starting together coalesce, so a restart costs one pass), and the migration seeded one
mark per dataset with tasks. Since 2026-11-27 no timer runs the sweep: a commit that wrote
a mark asks the deployment's one `RoundRegistryWorkflow`, which runs it 5 minutes later
and once more when a mark arrived during that pass (temporal-orchestration.md, Round
registry). The first mark after a quiet spell waits the full 5 minutes, the old row's
worst case, and a mark committed during that wait waits less. A pass reads the marks as
it starts, so a mark committed before that read is registered by that pass, and one
committed after it waits for that pass to end and then the full 5 minutes. A pass that
fails runs again after a wait that starts at 30 seconds and doubles with each failure (an
ask ends it early), then the full 5 minutes. A dataset that keeps failing keeps its marks
and is read less often than the old row read it. An idle deployment runs no pass. A failed ask is retried, and an ask lost with its process
leaves its marks for the next mark's pass or the next process start: the API, each job
worker and the dataset worker ask once at start when a mark waits, and the score
worker's start pass marks every dataset and asks. A local API started against the shared
database without its workers asks its own Temporal, where no control worker runs, so its
marks also wait for the hosted deployment's next mark's pass or next process start.
The sweep deletes exactly the mark ids it read in each dataset's
own transaction, committed with that dataset's rounds (one array bind, since asyncpg
binds at most 32,767 parameters), so a mark written meanwhile waits for the next
sweep, a dataset that fails keeps its marks, and marks of a dataset with no tasks are
dropped. It records each complete round in `completed_rounds` under its position (dataset,
configuration digest, round pool, round number) with its member trial ids and their
digest. A newly recorded round wakes its dataset's leaderboard, which shows the round's
Analyze button only once the id exists ([live-events.md](live-events.md)). The id never
changes: recomputation that changes the members replaces them
and increments `revision`, and a round that drops below full coverage keeps its row
with `incomplete_since` set until it is whole again. `GET /rounds/{round_id}` returns
the position, revision, dates and each member's trial, task, job and run group, listing
only members whose job the caller may see (`job_visible_to`, the run routes' rule), so a
task its author made private since the sweep drops out. Unlike the leaderboard it
refuses a visitor (401), since members name jobs and run groups the public table does
not show; it applies to every lane alike. A purged member run is left out the same way.
The sweep commits each dataset on its own, holding a per-dataset advisory lock from
before it reads the rounds, so overlapping sweeps from several workers never write a
stale member list back; a dataset that fails is logged and skipped, the rest are still
registered, and the sweep then reports the failure. Responses carry
`Cache-Control: private, no-store`, as every caller-scoped read does.

A completed round can carry published analyses (2026-10-08): reports a plugin such as
run-analysis wrote about the round's member trials. `POST /rounds/{round_id}/analyses` takes
the report packed as `.tar.gz` with `SUMMARY.md` at its root. It refuses, recording nothing: a
body past the upload cap (413); a report past the 2 GiB unpacked limit every bundle upload shares
(`MAX_BUNDLE_DECOMPRESSED_BYTES`; a report has no byte total of its own since 2026-10-21) or past the 100,000 members every
bundle upload allows, counting a repeated path and the archive root each time (no report-specific
file count since run-analysis 0.9.0 writes a file per attempt, owner 2026-10-21); tar extended headers past 1 MiB (global ones summed over the
upload, a member's own summed and at most 8, checked before tarfile reads them, as for every
`store_streamed_bundle` upload); a regular file at the archive root, a member name that is not UTF-8, a member path past 4,096 bytes, or a tree past the
reader's 100,000 entries with its folders, counted as members arrive; a file past the 2 MiB a reader can open; a
manifest past the reader's 16 MiB; or a `SUMMARY.md` that is missing or not UTF-8 (each 422).
An unknown round is a 404; a revision the round never had, or a round removed while the body
streamed, is a 409; a `revision` on a run group or jobs upload is a 422, since only a round
has revisions. These rules apply to every
round's analyses, whichever lane ran the round's trials. The route
streams the body file by file into CAS through `store_streamed_bundle` without holding a database
connection, and records an `analyses` row with target `round`: the round revision it read (the one current
when the upload started, unless it names an earlier revision), the round's membership digest when that
revision is current (null otherwise; the client never supplies it, and it is not a store
root), its manifest digest (a CAS root the sweep keeps), file count, producer, model and
publisher. Nothing is written to the host's disk.
Publishing needs the contributor role (or admin), as `POST /bundles` does, so a `lab` or
`dev` member gets 403. Any signed-in member reads every analysis, as they read the leaderboard;
a visitor gets 401. `GET /rounds/{round_id}/analyses` lists all of them (or the newest `limit`, when asked) newest first with `stale`
once the round's revision has moved on, `GET /analyses/{id}` adds the target's details, and
`GET /analyses/{id}/files/content` returns one bounded UTF-8 file found by its row. Since
2026-10-21 an analysis's files are rows in `analysis_files`, written when it is filed or
uploaded, and `GET /analyses/{id}/files?after=&limit=` returns them a page at a time by path
(1,000 at most, `next` naming where the following page starts), evidence only to its readers;
an analysis filed before rows existed is indexed from its manifest on its first read. The
detail no longer lists files. Leaderboard rows carry `latest_analysis_id`, the ready analysis of the highest revision and then
the newest upload, skipping an owner-only report because the board is one build for every
viewer (every dataset leaderboard; a round whose only reports are owner-only links none), and the table's
Analysis column links it to `/benchmarks/analyses/{id}`, which renders `SUMMARY.md`, each
capability group's reports and `results.csv` as a filterable table; images in a report
render as their alt text, so a published report cannot make a reader's browser fetch a URL,
and the results table mounts 500 rows at a time and offers a filter only for a column with at
most 100 distinct values. A ready report uploaded, filed or deleted on a round wakes that
dataset's leaderboard, so an open page re-reads the link ([live-events.md](live-events.md)). A
publisher whose account is later deleted reads as "Contributor",
since only contributors publish. The plugin itself stays
on the analyst's machine: only its report is uploaded, never the run files it read.
Every read still answers at its first path, `/round-analyses/{id}` with its `/files` and `/files/content`.

An analysis can also target a run group or a chosen set of jobs (ge-analyze, 2026-10-10), so
an entire run (an opened run group), a task's run and a trial's own run get reports too.
Since 2026-10-12 nothing picks a run for the user: the My tasks pick and the custom benchmark
card's "latest run" button are gone. `POST /analyses`
names exactly one of `round_id`, `group_id` or repeated `job_id` (at most 200 jobs, each a
finished `harbor_run`, while a read takes any `harbor_run` so a retried run keeps its analyses;
none or several kinds is a 422) and takes the same body and limits; `POST /rounds/{round_id}/analyses`
is that route for a round. The `analyses` table keeps the target kind, `round_id` and
`round_revision` together or neither, `group_id` only on a run-group analysis, and the jobs of a
jobs analysis in `analysis_jobs`; database checks refuse any other mix. A launch may narrow a jobs
target with `trial_ids` (stored in `analysis_trials`, returned on reads): each trial must belong to a
named job and each job hold one of them, or it is a 404, and staging records and stages only those
trials, so one model of a multi-model run is analyzed alone. Reads follow the
target: a round analysis is open to every signed-in member while every run it read is its
launcher's own (`analyses.public_inputs`, set at staging by `plugin_inputs.public_inputs`, since
a job's row and files go only to its owner and admins). An admin's launch reads every member,
and a report that read another member's run is read and listed only by admins and its launcher
(`analysis_facts`, and `list_analyses` before its limit). For non-admins, `list_analyses`
filters candidates before the limit on `public_inputs` or `submitted_by == principal.user_id`
(and `owner_only IS FALSE OR submitted_by == principal.user_id`), without running
group or report sharing in the outer query, because `analysis_facts` rejects any non-admin report
with `public_inputs = false` launched by someone else (including comparison sources); job
targets keep `shared_analysis_job` before the limit. Inside `analysis_facts`, sharing runs in
one `shared_analysis_grants` statement (`run_group_visibility.shared_analysis_grants_query`)
that checks `analyses.owner_only IS FALSE`, each distinct candidate `run_group` once (using
`MATERIALIZED` CTEs for contributing trials and trial-less jobs with `OFFSET 0` probes so
groups with zero trial-less jobs never execute the job probe), and each distinct candidate
named job against one candidate-anchored `MATERIALIZED` `_shared_job_ids` CTE
(`shared_report_jobs`). The statement is built once per shape and each read binds its own viewer
and ids (`_shared_grants_statement`; the keys and the reason are in
`okf/architectures/run-submission.md`). `analysis_facts` skips sharing early only for rows refused by their
own loaded columns or non-admin `jobs` reports whose immutable `job_submissions.submitted_by`
belongs to the caller, while keeping denial reads (`run_groups` and `private_jobs`) after the
sharing statement. `list_analyses` runs `analysis_facts` once
per 50-row batch, merges only kept rows' facts across batches (`_merge_analysis_facts`) so
rows cut off by `limit` do not alter kept rows' facts, and returns those merged facts so both
benchmark history (`GET /analyses?dataset_id=` / `?custom_benchmark_id=`) and target history
(`GET /analyses?round_id=` / `?group_id=` / `?job_id=`, `POST /analyses/by-jobs`, and
`GET /rounds/{round_id}/analyses`) reuse them without a second `analysis_facts` pass (STA-1242). A refinement report is
private to its originating Task QA conversation owner. Report reads reauthorize
its frozen source scope; other admins do not gain access. A report produced using
a private skill override has the same owner-only source checks even on a public
target, and launch marks its inputs private.
Publishing requires the group or job submitter, or an admin where the inputs
are not owner-only. History
also accepts a shared group or jobs reached through benchmark sharing. Both
jobs history routes check every requested Harbor run with `job_owned` or
`shared_job` in one ID query (STA-1242). The requested IDs bound the start
of the retry walk, not its ancestors. The first missing or inaccessible job
gives the same 404 in request order. Passing that check alone grants no report.
The list still checks each report's full inputs, private evidence and sources
through `analysis_facts`, including for comparisons. For report sharing, the
retry walk starts at jobs in `analysis_jobs`, including any outside the
requested set. Ancestors need no report link. `GET
/analyses?group_id=` or `?job_id=` lists them newest first; a job lists every jobs analysis
that read it. The web lists a jobs target through `POST /analyses/by-jobs` instead, the same
list with the same authorization, because a model row names more jobs than a URL can carry
(STA-759, HTTP 431); the body is `job_ids` with no maximum length, and `limit`, `cursor` and
`comparisons` as the GET takes them. The jobs lookups match those ids with one array bind
(`uuid_array`), since an `IN` list becomes one parameter per id at execution.
The GET `job_id` form stays for the callers that use it.
`GET /analyses?dataset_id=` or `?custom_benchmark_id=` lists every readable
`round` (dataset only), `run_group` and `jobs` analysis belonging to that benchmark newest
first (matching runs via `RunGroup`, rounds via `CompletedRound`, and jobs including regrades
via `run_group_membership.credited_membership`), excluding comparisons, refinements and events;
it checks the benchmark's own read gate first (`publication_exists` for a dataset,
`load_owned(..., edit=False)` for a custom benchmark, returning 404 to strangers rather than
`[]`), accepts an optional `cursor=<created_at>|<analysis_id>` keyset cursor with no `total`,
and filters every 50-row batch through `analysis_facts` so unreadable rows between readable
ones are skipped while filling the requested `limit`. The detail read names the run group's dataset or custom benchmark. Every
`/analyses` read sits behind the private cache boundary (`Cache-Control: private`), since one
URL answers each user differently, and a page of analyses costs the same few queries
however many rows it holds. The web
page still opens round analyses only; the Analyze buttons and run-group pages follow in the
ge-analyze plan's later layers.

The leaderboard executes its ranked page, exact total, communal progress, and
bounded missing-task page in one statement so the lineage and round aggregate is
materialized once per request. The missing-task page excludes the round's covered tasks
with an uncorrelated `NOT IN`, which Postgres hashes once. An anti join or `NOT EXISTS`
would rescan the round's trials once per dataset task, and `test_missing_task_window.py` (deleted in STA-107)
fails if a scan of them repeats. A live read waits for admission before it computes: one
request per principal and four per API process may enter. There is no deadline and no
`503`; a saved group's stored page takes no slot.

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
completed-grade filter excludes a `no_answer` label only where the agent produced no output tokens. The existing host END-observation/HMAC or Batch phase digest inspector must
revalidate the retained tree. Afterwards each details file is reopened, and its stat
identity and its bytes are compared with the first read, so changed bytes cannot supply the
classification. The bytes are compared because on Linux a same-size rewrite within one
kernel timer tick leaves size, mtime and ctime unchanged (STA-742). A conditional JSONB update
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
and grader jobs, subject to the existing retry count and retry spend ceiling.

A [truncated Docker import](per-task-image-builds.md) also counts as a startup
failure. The same retry count and spending limits apply. The builder never repeats
the command on its own. This applies to newly classified failures and leaves stored
outcomes unchanged.

Recipe failures and recipe execution timeouts remain `TaskImageBuildError`,
classified as `task_image_build_failed`, with the agent/verifier stage retained
and automatic retry disabled. It is an execution error,
not a completed zero reward. Source inspection and builds happen inside Harbor's
per-trial lifecycle so one invalid recipe does not cancel sibling tasks. The real
Docker fixture in `test_task_image_build.py` verifies that a good task scores while
a sibling with a failing Dockerfile has an exception and no verifier result. On
gcpbatch, a job ends at its agent phase only when its usage record reports nonzero trials
all without agent output, so a grader's `RegradeError` no longer replaces the exception;
otherwise it goes to grading
([two-VM GCP Batch](two-vm-gcp-batch.md#an-agent-phase-with-no-agent-output-ends-the-job-2026-11-19)).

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
`STATUS_TONE` colour when there is no stage. A finished trial whose page replays its
stream shows its recorded `complete` or `error` status and no phase while the steps
arrive, on every lane (`withRecordedVersion` in `web/src/data/hooks.ts`); a trial whose
row is still running keeps the live status. Once a trial replaces the pending panel, the
workbench header carries the same stage chip, so `running` and `grading` stay visible. It reads `stage` from `GET /jobs/{job_id}`, which the page re-reads on each change to
that job (a `job:` live event) until the job is terminal.

Draft run controls expose the same panel and preserve the exact job in the URL.
Reload verifies the job belongs to the selected draft revision before showing it.
A New run action exits that exact-job view so a completed run does not permanently
disable submission controls.

Optional log panels load only when expanded. The visible log panel re-reads when its job's
status or stage changes and supports explicit refresh at any time; failed pretrial panels
remain immediately visible.
The read a run's end starts keeps the text already shown until it answers, for the same viewer
and job (2026-12-25).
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
verifier directory is read, and `reward-details.json` is first. Local reads of trial outputs
(`ge_cli_core.harbor.safe_read`, shared by `attempt_outcome`, `verifier_details`, `reward_errors`,
`regrade_policy`, `retained_agent_metadata` and the CLI) open local files with
`O_RDONLY | O_NONBLOCK | O_NOFOLLOW`, walk parent components beneath the trial or verifier
root with `O_DIRECTORY | O_NOFOLLOW`, and require a regular file via `fstat` (`ManifestPath`
trees open directly). A symlink (live or dangling), linked parent, or special file such as a
FIFO is refused without blocking: `attempt_outcome` (`verifier/test-stdout.txt`,
`agent/trajectory.json`) and `retained_agent_metadata` treat it as absent (`None`), supplying
no stdout diagnosis, final message, or model-call count; `regrade_policy.collection_failed`
fails closed (`True`); and `verifier_details`, `reward_errors`, and CLI `read_reward` raise
their typed failure (`InvalidVerifierDetails`, `InvalidRewardErrors`, `InvalidRewardFile`) so
a tampered grader file never appears missing, zero, or passing (the trial keeps its reward
with no stored criteria on `InvalidVerifierDetails`, records `__verifier__` errored on
`InvalidRewardErrors`, and voids the local gate on `InvalidRewardFile`). Everything downstream
(`parse_reward_details`, the dimension-binding check, `classify_score_reason`, criterion rows)
is unchanged, so a new grader format costs one row. The CLI import path derives its retained
details file names from the same registry. `parse_reward_details` identifies a criterion by its
`id`, or by its `name` when it has none: RewardKit 0.1.8 writes `id` only when a criterion sets
one and always writes the `name`, unique within a reward, so a judge rubric whose criteria carry
only names (the code-review tasks) now stores one row per criterion with the judge's reasoning;
a criterion with neither is skipped.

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
(`test_a_tasks_rubric_is_read_from_its_manifest_though_never_materialised`, deleted in STA-107). `is_grader_path` in
the same module names the task files that define scoring, at the task root or in a step, for
Task QA's refinement packet (`okf/architectures/task-qa.md`); a reference `solution/` is never
one. A host bundle root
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

A grader that writes one JSON object holding a map of named scores needs no converter of its
own either (2026-10-07). `ScoreMapFields` names the field holding the map (criterion name to
a bool or a 0-1 score), the field holding the grader's own total, and optionally the fields
holding one rationale for all its scores, the judge's agent and the judge's model.
`_score_map` turns any such object into one dimension, `reward` by default: each named score
is a criterion at weight 1 whose id is its name, the rationale is every criterion's reasoning
(the grader gave one for all of them), and the kind is `llm` when a judge is named and
`programmatic` otherwise. The dimension score is the grader's own total, so a total that is
not the mean of its scores shows as the panel's "criteria give" notice. A rationale with no
scores at all is the dimension's note. Ingest catches only `InvalidVerifierDetails`, so the
converter refuses, and never raises on, a total that is not a finite number (a JSON integer
too large for a float included), more than `MAX_SCORE_MAP_ENTRIES` (200) scores, since the
one rationale is stored on each, a name over `MAX_CHECK_NAME_CHARS`, since the name is
the stored id, and a rationale whose copies together (its length times the number of scores)
exceed `MAX_DETAILS_BYTES`, since ingest scrubs each copy in full before it cuts it to
`MAX_TEXT_BYTES`. The same holds one step later, for every format: `parse_reward_details`
raised `UnicodeEncodeError` on a lone surrogate in any grader text (a judge's emoji cut in
half), and a NUL would have failed the row's insert. Such text is refused, never rewritten:
`bounded_reward_text`, the criterion id and the dimension name each raise `InvalidRewardDetails`, so the
trial keeps its reward and stores no criteria. Cleaning the text instead was tried and
dropped: removing a NUL after the scrub could rejoin a key the scrubber had not matched, and
could turn an error made of such characters into no error. PinchBench's
`grading_details.json` is the first row
(`breakdown`, `score`, `notes`, `judge`, `judge_model`, as `pb_grade.py` writes them in the
`pinchbench-grader` image). Until that row existed its trials showed a score with nothing
behind it, though the grader had written four scores and the judge's notes (trial
`e3e9887a`, task `pinchbench/humanizer`). `ctrf.json`, the CTRF test report pytest's
`pytest-json-ctrf` and other runners write beside a pass-or-fail `reward.txt`, is the last row
(`_ctrf`): each `results.tests` entry becomes a programmatic criterion named by the test, `raw` its
status, its failure `message` the reasoning. Only `passed` and `failed` tests are kept (a skipped
or pending one ran no check), each at weight 0: the task's reward file is the score, not a mean
of the tests, so the panel shows no mismatch. The report's own dimension scores 1 only when every
kept test passed, pytest's rule. An id is the test's index and name cut to 120 characters. Until that row
existed every pytest-graded task showed a score with no rubric (trial `ec1de365`, task
`benchflow/court-form-filling`: 3 of 5 tests passed, reward 0); CTRF criteria carry no
description, so `verifier-details-backfill` selects those trials again on a later run.

Ingestion finds the task by the basename of the trial config's task path (`results._task_dir`):
first among the job's own stored tasks (`_task_trees`), then, only when a caller names a
bundle root, as `<bundle root>/<basename>`. The recorded path itself is never opened: on a batch VM it is `/work/bundles/...`, and a trial
tree must not be able to point the reader elsewhere on the host. The bundle and the companion
file are resolved first, and one that a symlink leads out of the bundle root or out of the task
is not read. `task_bundle_root` defaults to `None`, so a caller that names no root reads only
the stored tasks. A missing task yields criteria without descriptions, never a failure.

Across local and stored trial artifacts, each grading-details request selects at most 32 reports and reserves at most 32 MiB for report and companion payloads before fetching. Root reports take priority over steps, and four companion reads may run concurrently. The route releases its pooled database connection after the authorizing task query and before it reads the task manifest and companions, or, when that query refuses an unreadable task, before it reads the reports, so a slow store holds no connection (2026-11-15). Omitted reports or rubrics produce an incomplete diagnostic; raw artifact access remains available.
Retained reads stop at the first present report in each verifier directory, including malformed or oversized reports, matching ingestion precedence. Criterion text uses the shared bounded ingestion representation; blank errors do not mark scored criteria as errored.
Registered reports over 8 MiB remain available as truncated raw artifact previews; grading interpretation marks them incomplete. Nonfinite values are refused before normalized report JSON is returned.
The verifier panel reads the registered retained report through `grading-details` and merges
indexed criterion rows beneath it. A criterion carries an `id` only when its rubric sets one, so before the merge `identifyCriteria` names an id-less one in a dimension's `criteria` by its `name`, as `parse_reward_details` does, on every lane, but only in a dimension that has no stored criterion rows under a recorded score. A dimension that has them is read as written, so its stored rows show where its report has no ids. Where one dimension repeats a name, a team-harness trial numbers the repeat `name#2` and every other agent's trial lists the name once. Where a later retry sets as `id` the name of an earlier id-less check, both stay listed, the earlier one as `name#2`; ingest refuses that report for every agent but a team harness. It takes a dimension's leaf details as `detail_leaves` does (one detail, a list of them, or a `kind: "group"` detail's nested `components[].detail`), and keeps each group it names, alone or as a list item, under that group's own score, with a kind only where all its leaves that have criteria state the same one, and a judge only where they all state the same agent and model. `services/api/tests/fixtures/criterion_ids_cases.json` is the one example the Python and web tests both read. Errored criteria become dimension notes. Task-declared
judge defaults are not reported as the model that judged an attempt, across ingest, repair,
and retained reads.

`ge-ingest verifier-details-backfill [--job-id] [--limit] [--after] [--dry-run]` stores criteria for
attested, non-failed trials that have none or lack criterion descriptions or reasoning. It loads task companions through the trial’s pinned task version and passes that tree directly to report collection, so archive restoration to a layered digest does not break the historical task reference. It adds missing rows, and fills missing text only when the recorded score and error agree; existing scores and text stay unchanged. A worker-local tree is re-attested before and
after the read, as the no-answer repair does. A tree the API fetched from the lane bucket
cannot be re-attested that way, because the batch attestation inspects the worker's two-phase
layout and the API holds one phase tree. It is trusted by content address instead: it was
read by the phase digest ingestion recorded, and the verifying reader checks the manifest and
every blob against that digest (SN-U7). The same holds for a tree recorded as `host_attested`:
the host checks passed at ingest, and a stored copy that matches the recorded digest is that
tree, so both backfills read it (`retained_evidence_validator`;
`test_a_host_attested_stored_tree_is_trusted_by_its_digest` (deleted in STA-107),
`test_a_stored_host_attested_trial_reads_its_retained_evidence`). A worker-local tree is still
re-attested under its own authority. Both commands resolve trials through one admin resolver
in `cli._admin_trial_resolver`, built from settings alone (no identity services, which an OIDC
deployment cannot build without its sign-in provider) and wired with the object,
private-evidence and lane-output stores; each resolve opens its own session, because resolving
closes it before object I/O. So `attempt-outcome-backfill --include-score-reasons` opens stored
trees too (`test_the_outcome_backfill_command_opens_stored_trees`); without that flag it builds
no stores, so the database-only agent-failure pass never depends on storage credentials
(`test_the_outcome_backfill_builds_no_stores_without_score_reasons`). A job whose evidence is a
protected projection (`cli_evidence_policy.protected_projection`, e.g. `numeric-grading-v1`)
resolves to its private original, so neither backfill reads it: no public criteria and no
score reason (`test_a_protected_projection_never_backfills_from_its_private_original` (deleted in STA-107),
`test_a_protected_projection_gets_no_score_reason`).

A trial counts as backfilled only when `storable_criterion_rows` accepts its details, the same
parse and dimension-binding check the write applies, so a dry run reports what a run would
store. Each trial commits on its own. A trial that raises is rolled back, reported as failed
and passed over, and the command exits 1. If the rollback itself fails the session is gone, so
the run stops there and names that trial as the place to resume from. With `--limit`, the report names the last trial it
considered, and `--after` resumes from it, so skipped trials cannot pin every page to the same
rows. The command contract includes missing-row insertion and text repair on existing rows. A full restart can reconsider reports with unavailable text; programmatic checks remain eligible because their retained reports can contain inline descriptions.

## Custom benchmarks alongside (2026-09-30)

Files this note covers changed for custom benchmarks
(`okf/datasets/custom-benchmarks.md`), not for outcomes. `openapi.json` adds the
custom benchmark, fork and private-version routes and the run group's
`custom_benchmark_id`. Classification and the run-facing projection are
unchanged; a run over a custom benchmark is an ordinary run group.

Benchmark detail rows gain Fork and "Fork selected". `CorpusTask` carries each
task's primary domain and capability keys for the fork dialog's prefill, and the
task-list query key gains a `forked` lineage slot (`forked`, `unforked` or empty)
for the My tasks Forks list. The dataset and custom benchmark pages now render
their task rows through one `TaskSetTable` (`okf/architectures/ui-lab-consoles.md`),
and `CorpusTask` carries the API's `run_readiness` as `runReadiness` when a task read
has it, which blocks selecting a row that cannot run.

The task workbench has an Edit control for the owner's private task. Private
collections are listed under My tasks; the Benchmarks index shows the public catalog.

The exported [owned-version append route](../datasets/custom-benchmarks.md#owned-generated-tasks) adds exact task versions to those memberships.

## Runner preparation (2026-10-01)

Jobs awaiting toolchain preparation report `preparing_runner` before capacity admission. It has the same neutral UI tone as `publishing` and `checking_images`. An exhausted preparation fails an unlaunched job with `runner_image_preparation_failed` and `failure_retryable=false`; it is not a scored trial. A running job must confirm provider shutdown before the worker records a permanent preparation failure.
When Compose admission refuses a new Batch phase, the worker waits for cancellation
to be confirmed, then records `environment_configuration` with `failure_retryable=false`,
the same classification a Compose refusal gets at claim.

## Continuation runs (2026-10-02)

A retained trial whose agent kwargs carry a harness's continue-until-budget shape
(`admit_continuation_kwargs`) projects as `agent_options.continue_until_budget =
true` instead of those kwargs. Since 2026-11-12 that key is outside a round's identity
(`ROUND_EXCLUDED_PATHS`): it is each task's own task.toml setting, so a setup's continued
and single-turn tasks share one leaderboard row and a run shows its own note. Any other
`continue_*` value leaves the configuration unresolved. Single-turn identities are
unchanged. `RunRead.continuation` projects the job config's record (`applied`,
`unsupported`; null for a single-turn run), and the completed-runs table retains it
for grouping and displays its note under Harness without a Configuration column.

## Skill overlay runs (2026-10-08)

A retained trial whose agent injected an uploaded skill overlay projects as
`agent_options.skill_overlay = "<manifest digest>"`, so an overlay run is its own
comparable configuration and never pools with the task image's own skills, and the
leaderboard prints the label. `evaluation_config` reads the host paths Harbor recorded
for `agent.skills` (`<bundle root>/sha256-<hex>/<folder>`, `materialised_skill_parts`)
and requires every entry to come from one overlay. Any other skills entry (a Harbor
source string, a bare host folder, or two overlays mixed) leaves the configuration
unresolved, as before. Trials with no skills keep their digests. Round completion
replays the overlay so a round keyed on one is filled by runs of it.

## Skill2Env integration (2026-10-01, removed 2026-11-21)

Skill2Env conversion was removed on 2026-11-21 ([removal](skill2env-authoring.md#removal-2026-11-21)), so no new candidates are made. The tasks it generated keep their immutable trial/task-version bindings. Their owner history is independent of later task publication, including transcript access. A confirmed owner deletion stamps the selected terminal job as purged and removes its reward rows; `completed_graded_run` excludes purged jobs.

The transcript read model retains the API's task name for trial-page orientation. This label is trial context, not a score or validity assertion.

## Analyses on a run (2026-10-11)

Benchmark Analyze offers explicit run selection and a baseline. Metrics read retained trial fields and traces; GE Analyze reads saved task findings and master reports. Comparisons retain source analysis IDs, inherit source staleness, and require access to every source. They are visible only to their launcher and operators, subject to the sources' owner-only restrictions; sharing source reports does not share a comparison report. A private previous report keeps a follow-up report private. Owner-only predecessors
set the same durable marker on recommendation follow-ups, independent of the current
active override and retained even when predecessor lineage is removed. Scored means and execution failures remain separate; missing telemetry is not zero.

The in-app plugin's button reads "GE analyze" everywhere (2026-10-12); Harbor's trial analysis
keeps "Analyze". A trial's page offers GE analyze for that trial's run (`job_id` on
`GET /trials/{id}`) once `GET /jobs/{id}` reads it as finished. Benchmark recipients
can read that job state with the same non-owner projection as run reads: environment
selectors and process references stay hidden, and raw model arguments are fingerprinted.
Single-run retry capability requires current task execution access, or a null-task job linked to the caller’s current draft revision. Stale, foreign and absent draft scope disable the action consistently with retry admission.

Shared run-group rows restrict mutations and operator retry-state requests to the submitter or an authorized operator. Other shared readers retain group evidence and execution lineage without requesting that owner-only state.
Fresh group launches and agent retries also require current execution access;
the single-run Retry agent control consumes the server capability.
Cancellation, recovery and retained-output regrade retain their existing rules.
Trial, task-workbench and expanded run-group controls retain shared report reads, but
permit a new GE Analyze launch only for the target owner or an authorized operator.
Analysis launch still checks its own target authorization. The run's newest ready
analysis shows that task's suggestions beside its outputs: the file the report's own
`run.json` names for the task (`tasks[<id>].report`), or the summary when it names none, so
the plugin's folder layout stays its own. The runs list's
opened run group offers GE analyze while some of its runs still go: an analysis reads what the
group has (`okf/architectures/run-submission.md`, In-app plugin runs).

Admin-only `POST /analyses/{id}/operator-cancel` stops private plugin executions
with an acknowledgment and no report metadata; ordinary reads remain owner-scoped.
That route and the launcher's `POST /analyses/{id}/cancel` mark the row, commit, then cancel
the `plugin-run/<id>` workflow, which files the run at once and stops a running stage at its
next heartbeat. With Temporal unreachable the cancel stands and the run stops at its next step.

Native Harbor analysis of an owner-only trial freezes a job-level `owner_only` marker
without claiming it executes the source skill overlay. Admission and wrapper staging
inherit either the trial marker or private source-job metadata. Shared job visibility
and ingestion honor both forms, and derived trials remain private after lineage deletion.

Cancelled Harbor analyses retain their terminal error and timestamp in analysis history. Markdown publication failures preserve the completed JSON result; opening the report retries publication.

Harbor analysis admission uses the configured token/rate estimate and stores it on each new job before gateway execution. Since STA-950 a new job also reads the prepaid launch gate after the spend ceiling, and an enrolled prepaid organization with no credit left is refused with 402 ([ADR-0046](../adrs/adr-0046-prepaid-launch-gate.md)). Default clicks reuse active jobs without another spend check; an explicit credential change conflicts with an active route. Readiness requires an available gateway and offers caller-owned provider API keys to repair a revoked BYOK credential on every lane.

Analysis report downloads commit lazy Markdown retention and release the database
session before streaming bytes. Wrapper retries reuse the saved CAS task reference
without reading the source artifacts. Docker and GKE materialize the saved bundle in a
private directory for each launch attempt. The worker checks that same directory and
passes it to Harbor. GCP Batch retries keep the CAS reference.

Analysis readiness resolves the same caller-specific previous target as launch, including its harness, model, route, and credential provenance. Readiness on the owner's keys applies the caller's `may_spend_owner_keys` authorization (a route is the caller's own key exactly when `route.is_byok`, that is when it names a credential); BYOK and self-hosted routes keep their existing funding rules on every lane.

Harbor analysis history pages return attempt metadata and report availability without loading or transmitting report bodies; the selected attempt still serves its report separately. This applies to local and hosted attempts. Credential repair uses the readiness preselection unless the caller explicitly chooses another key. Analysis-result traces accept the retained `analysis-report` artifact kind.

An explicit matching Harbor analysis target reuses the caller's active attempt with its still-runnable retained key, even when the source trial used another harness. Omitted-credential comparisons still reject a different currently runnable key after revocation, and never borrow another caller's retained key. Empty requests continue to reuse active work without new admission.

A successful readiness refresh invalidates a selected analysis credential absent from its runnable options and uses the current preselection instead; fetch failures preserve the previous successful choices. Snapshot scrubbing, wrapper assembly, and hashing run off the worker event loop on both lanes; cancellation waits for that bounded build before temporary staging is removed.


## Retained multi-step playback and usage (2026-10-12)

The artifact catalog exposes each retained step's agent trajectory and transcript
for local and stored trees. The conventional `agent/trajectory.json` read/download
can project combined playback of the step documents; each step retains its source
trajectory name and original step ID, and tool-call/result IDs are scoped to that
trajectory. Parallel trajectory boundaries do not create synthetic pause durations.
This projection counts expected missing trajectories in its usage coverage and
preserves the original per-step artifacts. It changes no outcome or validity gate.

Completed Batch agent evidence supplies retained usage and identity even when
the separate grader is incomplete. Verifier authority still controls rewards,
details and validity; collecting agent usage does not make the grader complete.

## Stored outcomes (2026-10-20)

Every `harbor_run` trial now also has a row in `trial_outcomes`, every job a row in
`job_outcomes` per task family it holds (an imported job with no `task_id` reaches its
families through its trials), and every grade a row in `trial_grades`. Since 2026-10-22 these
rows are rebuilt inside the transaction that changes their sources, for the changed jobs' lineages
only, so a commit and its scores land together (`okf/runbooks/worker-loop.md`, Stored score
projection). Readers:
`POST /runs/by-tasks` sums per-configuration totals and grade counts from these rows on its fallback path, while
the Tasks tab folds the same numbers from the outcome parts `runs.byFamily` publishes (STA-300)
(`run-submission.md`, Read-only bulk task results). The public listing's graded-runs read
shares its job and gateway-route column sets with the run-row ask registry
(`run-submission.md`, Stored run rows). Since 2026-10-21 every leaderboard
and rounds reader reads them through `eligible_round_trials`, which numbers stored rows
into a scope's rounds (the dataset leaderboard, the private leaderboard and its saved
comparisons, Run scores and the round registry sweep). A stored row counts only when the
trial and its lineage root both fall in the scope. Since 2026-11-18 a trial that is its own
root passes the root check without a second read of the scope's trials, and Postgres looks
up a regrade's root in one hashed read of them. The check's cost now grows with the scope's
trials, not with their square. On a 10,626-task test database the old check took 1.2 s of a
1.4 s rounds read, and production's plans for a 240-task dataset show the same hashed read;
`test_round_lineage_root.py` failed if a read of the scope repeated per trial, until STA-107 deleted its tests. The rows are
derived and never edited: `eligible` is the expression the leaderboards used to rebuild
on every request (the round statement, which includes `completed_graded_run` and
`authoritative_trial`; a job's own `eligible` also requires it unpurged), and `outcome_class` follows the run-group precedence of failed,
void, scored, then unscored, with `no_answer` kept as its own flag. `score_reward` is the
task's score dimension when scored (the reward map's `score`, `reward` by default);
`solved` is its pass dimension reaching 1 (the pass@k measure, `reward >= 1` by default);
the runs table shows `display_reward`. For a [team](#team-scoring) it shows the rubric's
`reward`. An absent or errored aggregate leaves the scalar empty even when the
table reports available dimension scores. The leaderboard and pass verdict use the same aggregate. The team
detail reads the verdict from the same reward rows as the displayed score,
even while saved outcomes await projection. A missing
aggregate moves a ranked team trial to ungraded. The dataset's sentinel still
applies to the aggregate. Solo trials use `pick_reward`. A reward map
row (`ge_core/reward_map.py`, resolved per task by `reward_rules.py` from its dataset,
or its fork original's) names the dimensions. A score equal to the row's sentinel
(sldbench, repo2rlenv-scaler: -1) never enters a mean as -1. After agent output
(`trial_policy.agent_worked`, the test a no-answer uses) it is a scored 0, unsolved; with no
output the run is ungraded, as a no-answer with no output is. Both graders write it for the
agent's failure: sldbench when no `law.py` was submitted, SCALER's `grade.py` for a wrong or
missing answer. The score worker's start-up pass (`project_queued`), once its repairs ran, runs
`score_projection.queue_stale_sentinels`, which queues each family whose counted, worked
sentinel trial is still stored ungraded; only the release with this rule runs it, so the older
release never drains those rows between Migrate and Deploy, and a projected family no longer
matches.

The view `public.trial_agent_worked` (migration `7b1d5e0c93af`) gives each trial's ID and the
answer of `trial_policy.agent_worked_sql`. It reads `trials` with its owner's rights, so a login
granted the view alone gets the answer and is refused `trials.harbor_payload`. The migration holds
its own copy of the rule, so changing the rule takes a new migration that replaces the view.

The contract (2026-10-28): a task's `reward` is a mean from 0 to 1, and a 1-or-0 is a pass@k
measure only. [A 2026-11-11 survey](../research/reward-scoring-survey-2026-11-11.md) found 81
published sets that write 1-or-0 while holding a partial count; of the 68 whose source scorer
was read, none scores a task as a fraction (13 are unknown). Whether those sets keep their source's 1-or-0 as
`reward`, with the fraction beside it, is an open decision recorded there. Score rows today, with `reward` as the pass dimension: DeepSWE (`f2p`),
hil-bench (`f1`), domainbench-24 (`criterion_fraction`), apex-agents and apex-accounting and
complex-constraints (`mean_score`), officeeditbench (`composite`), automationbench
(`partial_credit`) and the family deepsearchqa (`f1`). Plugin templates now write `reward`
as the mean and the verdict under its own key, so their rows name both: compose-swe
(`pass_fraction`, `resolved`), compose-swe-observability (`f2p_pass_fraction`, `resolved`),
deterministic-contract (`contract_score`, `all_pass`), sop-tools (`field_accuracy`,
`all_pass`), spreadsheet-cellmatch (`cell_accuracy`, `all_pass`), visualtoolbench (`ars`,
`all_pass`), spreadsheet-golden (`modification_accuracy`, `all_pass`; upstream accuracy needs
100% modification and 99.8% regression), swe-class (`resolved`), compose-gym, dolphinbench
and the two scipredict datasets (`all_pass`). A trial lacking a named dimension reads
`reward`, so a bundle published before its template wrote the verdict solves on `reward`. The task editor refuses writing a strict
aggregation (`all_pass`, `any_pass`, `required_pass`, `threshold`) on the reward.toml output named
`reward`; stored tasks that hold one still read. Every trial read takes its grade from
`reward_rules.display_reward`, which applies the same work test, so a trial read shows a
sentinel as 0.00 after agent output and as no grade without it. After a
row changes, `ge-api score-projection-check --reward-map` prints each row's before/after,
reading each family in its own transaction,
and `--reward-map --requeue` re-projects the families it covers. Each eligible row also stores its sample-order key and its
counted attempt's retained usage (earlier retried attempts add nothing since 2026-11-03,
`lineage_metrics`), one column per `RETAINED_METRIC_FIELDS` and per
`RETAINED_METRIC_LABELS` (`pricing_basis`, `recorded_cost_scope`,
`missing_trajectory_inventory`), so a dataset round read from stored rows keeps recorded
job-cost authority and partial-inventory coverage as the live path did. `ungraded` marks a
terminal failure or ungraded attempt that Run scores counts as an error. A run's root
trial stores `usage`, its own measurements and agent receipts across its retries, of which leaderboard usage sums only the counted
attempt's and Analyze's Retries and relaunches per round reads the others.

Beside each outcome the projector stores `trial_metric_values`: tokens, cost, phase times,
gateway counts, each scored reward dimension (`reward:<dimension>`), and the trace counts
(turns, tool calls, LLM calls, commands, tool-class shares, read:edit). Quality comes only
from what the grader recorded, under its own names; no measure is derived from a named
dimension, so a new grader's dimensions are stored with no code change. A metric the trial
did not record has no row, and a value built from only some of its sources stores
`complete = false`. They are read by the Analyze matrix in a later layer; every value the
registry shares with `projectRunObservability` equals what it derived for the same trial.

A regrade adds a grade and never replaces a run: every trial in a regrade lineage keeps
its outcome row with `root_trial_id` naming the run it grades, and `trial_grades` keeps
one row per grade, failed ones included, with `counted` true only on the grade the run
is scored by. A failed or errored regrade is stored but not counted, so the run keeps its
last successful grade, even when the regrade's job itself succeeded; among complete
regrades the latest `submitted_at` (then `job_id`) counts, as `authoritative_trial`
decides. A job's `best_display_reward` is the best `display_reward` among its authoritative
trials, taken from counted trials when any have a grade. Its `solved` says whether one of
those trials is solved. Since 2026-10-28 the runs table reads both through
`best_reward_summary`, so its Reward column and sort show the reward map's grade, not the
literal `reward` key. An agent rerun is a new run
with its own root. The evaluation configuration and judge stay on `trials` and are read
from there by trial id.

The completed-runs table reads them through the outcome parts `runs.byFamily` publishes
(2026-11-30, STA-300) and, where no replica answers, through `POST /runs/by-tasks` totals
(2026-10-20, PR 1137); leaderboards, comparison groups and rounds since 2026-10-21; catalog counters
move in a later layer, after `ge-ingest score-projection-check` reports no differences.
Each leaderboard response carries `scores_updating` and `scores_stale` for its tasks'
families, and the page says so, as the runs table's REST fallback does; a Zero-fed expansion
shows no such banner, since its rows arrive live. A family is updating while rows another
transaction left wait for the score drain or the score worker's start-up pass, and stale while a failed
projection's rows wait for the family's next change or the next start; its writes still commit
either way. Every reader (`score_state.py`'s
`family_states`) reads that status before its first stored outcome, so a projection
committing mid-read leaves the page saying "updating" rather than calling replaced scores
current (PR 1140; a statement-order test per reader). A page showing "updating" also
re-reads when the score drain lands (a `scores` live event) until the flag clears: Run
scores, the dataset leaderboard and its round progress, and the runs table.

## Browser benchmark reads

Benchmark pages read through the app's ordinary TanStack
Query client. The shared IndexedDB cache, its SharedWorker and dedicated-worker
fallback, Web Locks, restore hold and request queue are removed; `web/src/lib/benchmark-cache/`
is deleted. `useBenchmarkQuery` in `web/src/lib/benchmark-query.ts` wraps `useQuery`,
defaulting focus refetch on, and `accessFailure` in the same module is the
401/403/404 rule they share. `dataset-client.ts` and `custom-benchmarks-client.ts` use direct abortable
`fetch`; concurrent identical reads follow TanStack's own dedupe, and no worker or lock
serializes them.

`BenchmarkSession` (`web/src/lib/benchmark-session.tsx`) wraps `AccountScopedShell`
inside `ViewerQueryClient`. It deletes the legacy `ge-benchmark-cache-v1` database once
per page load, cancels and removes benchmark queries (`datasets`/`custom-benchmarks`/`search-v2`) on
an identity change from another tab, shows the account-changed notice with Reload until
the tab reloads, and broadcasts benchmark invalidations and purges across tabs. Sign-out clears the same
queries and announces the purge. A 401 or 403 on a benchmark read masks the affected
displayed results immediately and clears them again after cancellation settles, then
purges every benchmark query; a 404 clears that read's benchmark, keeping unrelated
results. A 404 on a detail, member, Standard-group or Model-group read clears that
benchmark's other reads. There is no stored result to authorize a later call and no
restore hold: the authenticated shell renders immediately.

Signed-in dataset leaderboards read Zero first (`useZeroDatasetRounds` and `useZeroDatasetRoundMembers`), keeping completed rows visible while missing tasks load and resetting the whole `["datasets", viewer, datasetId, "leaderboard"]` REST scope on withdrawal or disconnect after Zero answered.
On REST fallback, the dataset leaderboard's completed and progress sections keep one shared subscription
on the `leaderboard` key prefix, so one event re-reads both once. Each read records a
monotonic start order; a progress response that started before the completed response
cannot make a stale Building state win, and equal starts fall back to the completion
time with completed winning ties. The progress read still starts only after the
completed section answers and is not building, the progress retry rules are
unchanged, and its `placeholderData` suppresses any `401`/`403`/`404`-refused prior
query via `isQueryAccessRefused` (`web/src/lib/zero-revocation-gate.ts`).

Comparison readers keep their existing focus rules through the ordinary query client.
Leaderboard pages that a save invalidates are re-read by their query keys; comparison
settings stay in memory and are not persisted. The browser no longer records a
`benchmark-cache-restore` measure or keeps cache diagnostics.

## Imported attempts

Private imports retain earned and available points on the submission. The
history reader verifies an explicit weighted total against the criteria.
For a flat verifier with a matching unit score for every dimension it adds
the normalized sum as the primary reward. Matching dimension scores allow
floating-point roundoff. Legacy criterion lists without a dimension score
remain evidence and supply no reconstructed total. Missing or conflicting totals
stay out of comparisons, as do controls, incomplete records, trials whose lock
names no executed task digest and trials that match no version in the owner's
family. The importer records
the regrade parent before ingest so the grader inherits source failures.
Incomplete regrades and contradictory reward files retain their evidence
without superseding the previous grade. Regrades omit copied agent usage
from both the trial and its individual steps.
History groups authoritative scored outcomes by their recorded configuration
without inferring credentials. Uploaded grades never enter community
rankings, even if the task becomes public. Hosted jobs keep their existing
eligibility rules.

The common REST and Zero run reader takes the execution version from
`imported.version` when present. A missing match displays the start of the execution
digest, or Version unknown when the import recorded none.
The task used to store the evidence cannot supply its execution version, so `task_version` on the
run row and in the trial list is null for an import that matched none (`run_version` in
`services/imported_runs.py`, 2026-12-25, STA-1589). Runs launched here keep their version on every lane.

Since 2026-12-22 (STA-1077) an owner's graded lists and counts include their imports.
`listed_graded_run()` in `trial_policy.py` is `completed_graded_run()` or a stored
`imported_history`. It grants no access: an import is owner-only, and the reader column is
what keeps it from everyone but its submitter. This table is the one statement of what each
graded read applies.

| Read | Graded rule | Reader | Purged runs | `replaced_by_retry` |
|---|---|---|---|---|
| Runs list, live, with `graded_only` (`run_conditions`) | `listed_graded_run()` | `job_visible_to` | left out unless `include_purged` | left out |
| By-tasks list, live (`graded_run_conditions`) | `listed_graded_run()` | `job_visible_to` | left out | left out |
| Stored `graded` flag (`_facts` in `run_list_rows.py`) | `listed_graded_run()` | none, the flag is per run | none, stored beside it as `purged` | makes the flag false |
| Stored lists and counts (`_conditions` in `run_list_reads.py`) | the stored flag | the reader's stored keys and live shares | left out unless `include_purged` | through the flag |
| Live viewer, `public` and `evidence` counts (`_graded_counts_select`) | one arm per rule of `listed_graded_rules()` | `job_visible_to`, or the audience's clause | left out | left out |
| Live `signed_in` count (the same function with `shared_jobs`) | the `completed_graded_run()` arms alone | `job_evidence_allowed(None)`, which no import passes | left out | left out |

The counts read one arm per rule instead of one OR. On synthetic data (28,280 runs, 280 of
them imports, warm local Postgres 18) one owner's counts over 362 families took a median
435 ms before, 590 ms with the OR and 445 ms with the arms.

An import that is not purged and that no retry replaced is one listed run, whatever its
status or label. A graded trial is still a `counted_trial` that is authoritative, so a
control counts, and an unfinished or incompletely graded import does not. A regraded import
and its regrade are two listed runs with at most one graded trial between them.

`services/imported_runs.py` states the label (control, partial, regrade, ungraded, in that
order), the models and the comparison key for `RunRead.imported`, `RunTrialSummaryRead.imported`,
`TrialDetail.imported` and `task_run_totals`. On a run row `comparison` is set whenever the import is
comparable and has a configuration, including a superseded original for row display. An import whose
files are not proven to be its version's is not comparable, so it keeps a row of its own
([ADR-0076](../adrs/adr-0076-private-job-history.md)). A superseded
original keeps its row but is excluded from `pass@k` and totals: `task_run_totals` counts only the
viewer's unpurged imports that pass `scored_import` (`authoritative`, `outcome_class == "scored"`,
`score_reward` not null, `status == SUCCEEDED`, and `solved` not null), and sends no statement for
them when the page holds no comparable import.

In the web app a run row's own `imported` record decides how an import shows
([private job history](../datasets/custom-benchmarks.md#private-job-history)). The task table groups by
task version and `comparison`, and only attempts that pass the `scored_import` rule join a
group. `familyTotals` folds the same totals from the owner's Zero rows. `outcome_class` is not
published, and the web app needs none: a comparable import that succeeded with a reward is always
`scored`. `runDestination` opens a superseded original through `imported.trial_id`, since its
`trial_ids` are empty.

## Hosted team-harness evidence, rubric revisions, and withheld grades

`packages/ge-core/src/ge_core/harbor/team_evidence.py` (`parse_team_evidence`,
`merge_team_member_evidence`, `result_team_seats`) parses confined, non-symlink
`agent/hub/{lifecycle,usage,messages}.json`, `agent/<seat>/trajectory.json` (`SEAT_PATH`,
`MAX_INGEST_JSON_BYTES`, skipping unfetched manifest files), and `result.json`
`agent_result.metadata.team.seats`. With hub/trace evidence observed, silent seats classify as
`"unassigned"` (`assigned = false`, `assignment_count = 0`; else `"unknown"`), distinct from
`"startup_failed"`, `"errored"`, `"timed_out"`, and `"completed"`. A recorded `assigned` wins; else an
`"unassigned"` seat reads false, and any other, a failed start included, reads true when it got or sent a message,
took a step, called a model or left a trace, and a failed start with none of those reads false (STA-1590). A seat's `observed_reasoning` is the level its
trace names in `agent.extra`, else each level its CLI's own session log states (`effort_log_fields`, read at ingestion from
the seat's folder when it has a trace), else its `lifecycle.json` record's, else its `result.json` record's, under `reasoning`,
`effort` or `reasoning_effort` (STA-1591). Several levels are stored as `high, low`. An imported run's logs are not read
(`task_history._team_evidence`). Its planned role, labels, harness, model and effort come from the job's frozen `job_team_seats`,
else from the roster of the one stored version the job ran (`planned_roster`), as
[ADR-0098](../adrs/adr-0098-launch-from-a-packages-start-sh.md) says for a `start.sh` run and [ADR-0076](../adrs/adr-0076-private-job-history.md) for an imported one; planned `labels` keys override observed seat `labels` while observed-only keys are kept and scrubbed before persisting to `trial_team_members.labels`, without altering `evaluation_config` digests (STA-1836). That plan is the job's own, so ingest stores it on every lane even when the
run's files are not read as evidence, as after a cancel: such a seat is `"unknown"` with nothing recorded beside its plan, and
a later record of the run replaces it (`recorded_agent`, `services/trial_policy.py`). `NEVER_WORKED` holds the two states
of a seat that made no model call, `"unassigned"` and `"startup_failed"`. The authored-run state
(`_agent_ran` in `services/authored_runs.py`) asks `_worked`'s rule of a `start.sh` run's stored seats:
neither of those states, a CLI other than `script`, `assigned` not false, and more on record than its plan. No column holds an exit, so a seat whose record
says `not_started` or `not_installed` and that is stored as `"unknown"` counts there, though `_worked` rules
it out. Two seats do not count there though they may have worked: one that failed to start in one of several
steps, stored as `"startup_failed"` for the whole trial, and one with no trace, steps or counted calls that
the hub's message log never names, stored with `assigned` false. A seat's input, cached and output tokens
come from one source (`seat_tokens`, STA-1592): its own trace when that has input and output, as an ordinary
trial's do, or else its entry in `usage.json`. An input or output of 0 there is no count, because the hub logs
0 for a call that reported no usage, and a trace whose counts are all 0 yields to an entry that has both. Its
cost is the trace's, a token-price estimate included and stored with no mark, or else the hub's when it priced
every call (`seat_recorded_cost`). Without either, `cost_usd` is null and `unpriced_requests` keeps the hub's number of
calls it had no price for; that number is null beside a trace's cost. `usage.json` is read with Harbor's input
sum, failing closed to `null` if any present component is invalid; `cost_usd = null` when all requests are
unpriced on 64-bit counts and `usd` is 0/null; and 32-bit bounds for `sa.Integer` fields.
`retained_agent_metadata._team_seat_directories` reads `result.json` bounded to
`MAX_INGEST_JSON_BYTES` (`_team_result_seats`), gating seat-directory scanning on
`is_team_trial_payload` (`team-harness` or non-empty `result_team_seats` on the trial or a valid
step) so folders alone never infer a team when `result.json` is absent or non-team, keeping
expected seats declaring `trajectory` in `result.json` plus present/symlinked `agent/<seat>`
traces so missing or linked traces never present partial coverage as complete, and
`retained_job_metrics.harbor_inventory_matches` counts declared traced seats (or `1` on trace-less
runs) whenever `is_team_trial_payload(record)` holds.

In a task with steps, Harbor moves `agent/` into `steps/<step>/agent/` when each step ends and
leaves the trial's own `agent_result` null. `parse_team_evidence` reads each step's folder with
that step's `step_results` record, on hosted and imported runs alike, and `_merge_steps` keeps one
row per seat. The steps go in `step_results` order, then by first `launch_utc` for folders no
record names. A step with no team files and no seat records is left out. The row's state is the
first of `_WORST_FIRST` that any step gave. Each figure adds up the steps and is `null` when a step
the seat worked in lacks it (`_total`). `StepRecords.activity` says what a seat did in one step, for these rows and for
[the stored seat and step metrics](prepared-display-reads.md), from the step's lifecycle and usage logs, result, traces
and message log (STA-1839). The hub keeps its board between steps, so a step's
`messages.json` repeats the earlier ones, and only messages numbered above them count. CLI, model,
version, trace path and digest come from the last step that left a trace, else the last that names
them. The effort lists each level that any step names, in step order (STA-1591). `retained_agent_metadata._agent_directories` counts every step's seat traces for the trial's
totals whenever `result.json` satisfies `is_team_trial_payload` (`team-harness` or valid explicit
`agent_result.metadata.team.seats` on the trial or a step via `has_explicit_team_metadata`), and
`harbor_inventory_matches` counts the declared traced seats of each step that started an agent (or
`1` where a step declares none). In `results.py`, `_is_team_payload` delegates to
`is_team_trial_payload`. Ingest checks the trial and agent records for a team. A regrade also
checks the original run. A replay without authoritative seat evidence can reuse stored members.
These checks govern team usage, cost and member writes. History import reads a matched version's
roster for a team attempt without a parent.
The repeated-name rule in `storable_criterion_rows` still requires `team-harness`.

### Seat scores and seat use

A team grader can give each seat its own score in `reward.json`. [ADR-0111](../adrs/adr-0111-team-agent-analytics.md)
has the keys and the rules for a task with steps. When a reward map has the `seat_scores_v1` key, `team_rewards`
(`ge_cli_core/harbor/seat_scores.py`) leaves that key and the seat keys out of the team's dimensions, so they
are never a `trial_rewards` row, a main score, an imported criterion or a point. The step rewards in the Analyze snapshot
(`_team_grade` in `services/observability.py`) and the reward count of an import report leave them out too. So do `se run`
and the local gate, through `read_reward` in `ge_cli/_harbor.py`, where a file that scores only seats counts as having no
rewards. `read_reward` takes a JSON `true` for a declared seat value, which Harbor reads as 1.0, and still refuses one
for the team's own reward. A map without the key keeps every dimension, one named `seat_scores/...` included.

Three records keep the grader's whole map: the stored `harbor_payload` with `reward.json` itself, the run-analysis
plugin's evidence, and the provenance file of a gateway smoke run (`_gateway_smoke.py`).

Ingest stores the seats under the grading trial's own id (`store_seat_grades` in `services/seat_grades.py`) whenever
the record decides the grade. It deletes that trial's report, then writes what this record declares:

| Report `status` | When | Seat rows |
| --- | --- | --- |
| no report | The record declares nothing, or the trial was cancelled | none |
| `ok` | The declaration follows the contract | One for each seat scored or marked not used |
| `unavailable` | The grade is not `complete`, the seats are not known, or a step gives no usable declaration | none |
| `malformed` | The declaration breaks the contract | none |

The declaration never changes the team's own grade. A seat the grader leaves out has no row. A replay without a grade of its own keeps
the stored rows. A regrade is checked against the run's seats and takes no seat score from the grade
before it. When a replacement fails after it was graded, `_fail_one_attempt` deletes its seat rows and marks its
report `unavailable`. The refusal repair (`soft_refusal_backfill`) deletes the report. `attempt_outcome_backfill`
does not bring seat scores back. The rules are the same on every lane.

`trial_team_members.activity_state` says whether a seat did any work, from the run's own records (`seat_use` in
`team_evidence.py`), and `activity_provenance` lists the reasons:

- `used`: the hub counted calls or tokens for it, its trace or record has steps, it sent a message, or it is a script that was
  launched and exited.
- `not_used`: the launcher says it never started, its start failed or it was given no work, and no record leaves that in doubt.
- `unknown`: anything else. A launched seat with no work on record is `unknown` when the hub's call count is missing,
  as it is for a `PlainTeam` run, which writes no `usage.json`.

Over a task with steps, work in one step makes the seat `used`. It is `not_used` only when each step that ran an agent
says so. The grader's not-used marker is stored apart from this state, and neither changes the other. When a run is imported
again, `unknown` never replaces a stored state, and the reasons stay with the state they gave (`_fill_team_seats`).

`trial_policy.complete_grade` and `trial_policy.outcome_class` both guard `Trial.grade_status`
against `"withheld"`, `"incomplete"`, and `"errored"` (`IS DISTINCT FROM`, NULL-safe).
`complete_grade` shares one bound parameter per status across its trial aliases.
`score_projection.compute_family` projects withheld, errored, and incomplete `grade_status` trials
as unscored (`score_reward = null`, `display_reward = null`, `solved = null`, `counted = false`),
preserves `"withheld"`, `"errored"`, and `"incomplete"` in `_grade_status`, copies
`grader_task_digest` and `rubric_revision` into `TrialGrade`, and emits no empty-reward grade rows
for non-withheld trials lacking rewards and a retry parent, while genuine `reward = 0.0` stays
`score_reward = 0.0`, `solved = false`, `TrialGrade.status = "scored"`.

`TrialDetail` exposes `grader_task_digest`, `rubric_revision`, `grade_status`, and `team_members`.
For a regrade, `trial_projection.load_trial_detail` reads the original run's members when the
viewer can see the run and it has member rows. Otherwise it reads the requested trial's members.
It hides `startup_error` when the detail is redacted or `viewer_owns` is false for the trial
that holds the seats. It computes team reasoning-effort labels for `team-harness` and any trial
with members. It uses `display_solved` for `team-harness` and `TrialOutcome.solved` otherwise.
`trial_policy.grade_status_unscored` and
`trial_projection.apply_trial_grade_summary` suppress reward and solved values for `"withheld"`,
`"errored"`, and `"incomplete"` grades consistently across `/trials/{id}` detail, `/trials` list
(`routers/trials.list_trials`), and shared `runs.trial_grade_summaries`.

### Team scoring

A trial or step that declares seats enters team scoring even under a different harness (STA-1837).
The lineup earns one net `reward`. With no scored aggregate the team has no score, even if
a dataset maps a different dimension. The dataset's sentinel rule still applies.
Ingest records `harbor_payload.lineup_digest` for a lineup that normalizes, even if ranking fails.
The roster check in `evaluate_configuration` returns `no_model_info` for a missing or empty roster. For a hosted
operator, ingest and configuration repair require frozen seats because an upload can name its own classes.
Other launchers keep their own option checks. A custom team's `agent_options` also names its `outer_harness`.

[ADR-0063](../adrs/adr-0063-team-evaluations.md) sets the order of lineup evidence. For a seat with no
plan, `member_seat_config_map` takes the first harness that `seat_harnesses` gives for its program and model,
or the program itself. Trial detail derives `drifted` with `seat_drifted`. It compares known harnesses
and models and accepts a model reported without its provider. When a plan names effort levels, an
observed level outside that set counts as drift. A regrade looks for members on the retry parent's
projected root, falling back to the parent itself or, without a parent, the source agent job's trial.
Without member rows, ingest and configuration repair read explicit custom seats from the run's
retained result. A bare `team-harness` result cannot supply a plan. Ingest checks the run's team
evidence before deciding whether a regrade or replay has a complete cost.

To admit a solo score, ingest, backfill and public scoring follow each grading job's
`source_agent_job_id` and retry parent trial to their jobs. A cycle, a retry with neither
source nor parent job, or any job with a `start_sh` key, frozen seat or first agent named
`team-harness` rules out a solo score even without a roster. An explicit source survives
when the replacement owns its parent trial. In-place grading alone does not identify a team.
`team_scoring` requires Temporal on both jobs. An imported `start_sh` cannot prove a launch.
Ingest, backfill and the worker use `package_credential_sources` for funding.
The grading job's selectors take precedence over launcher defaults.

On a private custom benchmark, a verified launch keeps its setup with any login, unknown
funding, a shared judge login or an in-place grade. The roster, agent, environment,
verifier and judge settings must still pass their usual checks.

On every lane, another person's public team trial needs dataset proof to count toward
Best grade, Trials and pass@k in task history, even for admins and readers with a share.
The submitter keeps their eligible trial. Private trials keep their usual rules.
A visible grade without proof appears separately for other readers. Both the API and
Zero omit individual trials from configuration and import totals. See [stored run rows](run-submission.md).

Dataset boards (including creator views), live published benchmarks and campaigns require
`judge.team_public` for teams. The current grade must run separately, even if it replaces
an in-place grade. Frozen grants must match the names and exact models
of every non-scripted seat, with at least one such seat and no extra grants.
The server accepts `byok` bindings and validated single-model proxy routes. No seat may
use either judge's login. The judge checks must prove isolation and any required funding.
For a `start.sh` team, the agent job's saved BYOK grants must match their frozen gateway
routes by seat, credential and exact model. When a seat's command writes a namespace
before the model (`--model maker/{model}`), the launch saves it with the grant as
`command_prefix`, and the seat's model is compared without it. The runner account that Batch
jobs share (TM-27) does not keep a package off these boards. The agent and grading launch
envs take no saved credentials; their nonempty values must match reviewed judge selectors,
and `JUDGE_ENV_*` values must be empty. An imported launch cannot prove these grants.

The flag belongs to the grade. Round identity, judge grouping and API output omit it.
The public scoring query, Runs grade summaries and backfill recognize recorded seats,
`team-harness` on the trial or in the result's agent info, a truthy lineup digest or
explicit seats in the result or a step. A result seat needs a nonblank name and an object
value. For a repeated valid step name the last record wins.

Backfill revisits team setups missing the flag and separately graded package setups with
a false flag and nonempty gateway grants. It keeps an existing lineup and requires
proof for the same digest. It can replace an old single-agent setup when the retained
evidence establishes a lineup. If reconstruction fails, including a regrade missing its
source job, it keeps the stored team trial's setup and writes false. An unchanged package
record is not written again.

The package agent must name a Python `module:Class` in `import_path` or, when absent, `name`.
It takes no model override or nonempty agent kwargs. A custom environment must also name
a class and may set boolean `delete` and `kwargs.keep_containers` (defaults true and false).
Its type may be unset, `docker` or `team`. Other environment controls must keep their defaults.
The ordinary Docker and verifier checks still apply. The setup records `agent_options.launcher`
as `package` and `agent_options.package_class` as the agent class. For a package environment
it also records `environment.package_class` and both retention flags.

A team run as one ordinary task ([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md))
names `team_harness.harbor:PlainTeam` as its agent, in the task's own environment, on GCP Batch and
local Docker. `_without_team_launch` sets aside what the runner adds for it: the seats file's path, the
agents' model hosts and their setup hosts, with the vendors' install script hosts
(`offered_installers`) among them. A setup host that no harness has, a seats file
elsewhere, or any other option leaves the trial with the label `agent_option_not_accepted`. The
document records the environment's type as `team`, like the team's own classes, and whether the
task's image was built, which no digest covers (`ROUND_EXCLUDED_PATHS`).

A trial that ran on an operator (GCP Batch) names the operator's classes instead, which hold the
place of team-harness's own two (2026-12-23). Its job keeps the operator's
agent, environment and verifier paths in `harbor_job_config["team_operator"]`, and
retries and regrades copy that config. The duplicate-submission compare leaves the key out, as it
follows from the contract there. `evaluation_config_lineage.team_operator_classes` reads
them for ingest and the backfill, and `evaluate_configuration` takes them as `team_operator`;
without them it expects team-harness's own (`_LOCAL_TEAM_CLASSES`). The stored document holds no
class name, so trials with the same seats, judge and payment share a digest whichever classes ran them.
An operator's or a laptop's trial keeps the label `agent_option_not_accepted` when its agent or verifier
names another class, or its environment names one that is neither the team's nor one of the
runner's own Docker ones.

A hosted job from before that has no `team_operator` key, so ingest refuses its trials with that
label. `evaluation-config-backfill`, and the soft-refusal repair that calls it, resolve them from
the installed operator (`GE_GCPBATCH__TEAM_OPERATOR`) while its `contract_id` is the one in the
job's `team_execution`. Run the backfill before that `contract_id` changes, and again after such a
trial is ingested again. A `team_operator` of another shape, which an imported job's config can
hold, counts as none.

`evaluation_config_lineage.load_job_team_seat_rows` and `team_seat_config_map` load frozen
`JobTeamSeat` rows for both `results.py` ingest (`ingest_job_result` / `ingest_trial_result`) and
`evaluation_config_backfill.backfill_evaluation_configs`. A regrade uses its
`source_agent_job_id` when present.
Each row comes with its `job_seat_credentials` row. For a seat on a self-hosted model,
`self_hosted_setup` adds the build that row's binding froze under the names an ordinary run's record
uses: `model_quantization`, `model_parameters` and `model_load_settings`, where an argument list is a
fingerprint (2026-12-24, STA-1072). Two builds of one model are then two setups. The model's own
reasoning setting stays in `model_parameters`. The seat's `reasoning` holds only an effort picked for
it, and a launch refuses one on a self-hosted model today, as it does for an ordinary run.
The context window is left out, since it splits no ordinary round. A seat with no build adds none of
these keys, so its lineup keeps its digest.
In `results.py`, `_read_lock_metadata` reads lock-first `task.digest`, `grader_task_digest`, and
explicit `rubric_revision` from `lock.json`; `_resolve_rubric_metadata` prefers lock metadata over
`verifier_result` metadata (used when `_sidecars_allowed` holds) and leaves `rubric_revision` `null`
without an explicit revision. `_grade_status_and_authority` shares `_ingest_rewards`'s authority
contract (`absent`, a withheld grade, explicit reward map,
`reward_errors`, `attempt_failure`, or fatal egress): non-authoritative replays exclude
`grade_status`, `grader_task_digest`, and `rubric_revision` from `Trial` `on_conflict_do_update` so
stored grade and rubric columns stay intact. On every lane a grade is withheld (`_reward_withheld`)
where the trial or a step holds rewards and `reward_valid` is `False` on that record or its
`verifier_result`. Harbor computes the trial's flag as `False` whenever the trial has no rewards, so
there it says nothing and the other rules here decide (STA-1572). No writer is known for the flag on a
step or on a verifier result. History import hands ingest the rewards marked invalid on the trial or
its verifier result, keeping a verifier's mark, so that ingest can withhold them. Withheld grades set
`Trial.grade_status = "withheld"`, clear scored `TrialReward` and `TrialCriterionResult` rows, keep
`reward_errors`, and suppress `error_zero`/`scored_error`, while genuine `reward = 0.0` persists as
`grade_status = "complete"`. For team trials, `TeamEvidence.has_artifact_evidence`
distinguishes hub and trajectory evidence from metadata alone. Ingest checks for seat names that collide
after scrubbing before it writes the members. A metadata replay keeps the run's stored observations
(`recorded_agent`) for both scoring and display. When the run has just a plan and the replay
still identifies a team, ingest fills in the saved plan if it has neither frozen seats nor a
task roster. An authoritative empty roster clears stale rows.
A `team-harness` trial's input, cached and output tokens are stored together, from the first source
that counted every seat (`_team_tokens`, STA-1077), because Harbor's sum leaves out seats whose CLI it
does not count. The order is: the seats' own tokens added up when `TeamUsageSummary.counts_tokens` holds
(at least one seat worked, had calls or tokens in the hub's count or left a trace, and each that did has
input and output tokens); the traces' totals when `untraced_seats` is 0; the gateway's when it metered the run, which
has no cached count. So the total is the sum of the seat rows (STA-1592), and it leaves out the hub's calls
that are in no trace, for each seat whose tokens come from its trace. Where a counted seat has no cached
count, the cached column is null and the others' sum stays known (`counts_cached`). A source with a total below an amount
already known is passed over. For the seats' sum that is what this read knows, so a read that counted every
seat replaces a larger total stored before; for the other two it is also what an earlier read of the trial
stored. When none is left, all three columns are null and `_ge_retained_metrics.known_*` keeps the largest of
the seats' sum, the traces' and the recorded amount (the gateway's where Harbor recorded none), and of what an
earlier read stored there, so the trial page reads `X · partial`. A seats' sum or recorded counts with none
above 0 are left out, because that source counted nothing; a 0 beside a count of the same source is kept and reads
`0 · partial`. A count with no total covers one trace fewer than
expected at most (`with_known_trial_tokens`), because leaderboards and public run labels read full
coverage as a total. `_project_team_run` stores the sum of the trials'
totals on the job when it read every trial and each has one, and no total otherwise.
`backfill_cost_metrics` loads persisted `TrialTeamMember` rows for every trial in the batch
(`trial_artifacts.team_member_inventory` via one `uuid_array` `ANY` bind), treats a trial as a team
when `trial.agent_name == "team-harness"` or persisted member rows exist, collects seat traces with
`collect_team_trace_coverage(..., team=True)`, and requires whole-trial trace coverage before
settling cost (`_team_traces_cover_trial`): every collected trace must come from a seat directory
(never root `agent/` fallback), `usage.untraced_seats` must be 0, every expected persisted seat
(traced, positive usage, or observed non-script seat passing `seat_may_have_worked` with raw
`not_started`/`not_installed` exits from `team_inventory_signals`) and persisted `trajectory_path`
must be covered by priced seat traces on disk, every named step/seat entry and count in
`_ge_retained_metrics` (`trajectories`, `total_trajectories`) must match priced seat trace origins,
and a `missing_trajectory_inventory` summary is accepted only when persisted members or an explicit
hub/result seat roster recover the inventory. Team trials keep their tokens as ingest stored them.
Importing an uploaded run's same files again applies this rule to its stored trial, run and cost record
(`reread_team_tokens`, called by `task_history._fill_team_totals`, STA-1592). The trial keeps its cost.
Three limits: a successful call that reported no usage counts as 0 in the hub, which shows only when the
whole input or output of a seat counted from there is 0; a replay that carries only `result.json` marks a whole
count as partial; and a trace that ends early, because its seat was cut off, counts as it stands, as an
ordinary trial's does.

A `team-harness` trial's Harbor cost adds up only the seats that report one to Harbor, and the hub's
total skips calls it has no price for, so neither is the trial's cost by itself (STA-1077).
`settled_cost` decides for the trial, the run and `backfill_cost_metrics`: it takes the largest amount
any source found, and calls it the whole cost only when a source that counted everything reports as
much, rounding aside. For a trial those sources are:

- the seat traces, when each is priced and no seat is missing
- the hub, when `TeamUsageSummary.covers_trial` holds: it counted calls, none is unpriced, and its count
  names at least one seat and every seat that worked or left a trace
- the gateway, when it metered the run

A seat that worked and left no trace (`untraced_seats`) counts as one more expected trace. A seat
worked when the hub counted calls for it, or when its own lifecycle or result record does not rule it
out (`_worked`: a script, a seat never started or assigned, and a failed start did not), so a seat on
its own CLI login, whose calls pass no hub, is not missed. A self-hosted agent's cost stays what
`_gateway_metered_cost` gives.

`ingest_trial_result` stores `cost_usd` only for a whole cost. Otherwise it is null and
`_ge_retained_metrics.known_cost_usd` keeps the amount (`with_known_trial_cost`), with at least one
trace counted as unpriced because pages read full coverage as a whole cost. The trial page then reads
`$X recorded · partial`, or shows the token-price estimate where `estimate_retained_cost` made one.
A $0 from the hub or Harbor is not kept as a known amount, because the hub logs $0 for a call it
refused.

When the hub supplies the partial trial amount, `known_cost_source` is `hub` and
`cost_usd_covered_trajectories` is zero. The trial keeps `total_requests` and
`priced_requests` (total less unpriced) when the total is positive and the priced
count falls between zero and the total, inclusive. Even a hub that priced every
request can miss a seat that used its own login.

For [STA-1839](https://linear.app/standard-environments/issue/STA-1839),
`seat_cost` prices each request in a seat's call inventory separately.
A recorded cost takes precedence over an estimate for the same request ID.
For standard calls with token counts, the estimator tries a matching frozen route,
then provider-qualified prices. GE's stored OpenRouter catalog, read at any age, can price
models the bundled list and live fallback lack. The bundled list does not price a turn of
several requests whose summed prompt passes a long-context rate's limit.
The same rule applies to the live estimator's published fallback tiers. A fallback estimate
also needs each missing cache count when that bucket has a different or unknown rate.
A missing price or a request count larger than the inventory leaves the complete
amounts empty and keeps the priced subtotal. A complete amount that includes an
estimate goes in `estimated_usd`. A wholly recorded amount goes in `measured_usd`.

Pages show an estimate before a known amount, and an estimate adds up the traces alone. So
`with_known_trial_cost` drops one that is below the known amount, for a team trial and its run.
`backfill_cost_metrics` skips a trial whose cost is not whole.
A replay never takes over a stored `harbor_context` total as whole, because an older version stored
Harbor's sum and partial hub totals that way: the trial has a total again only when the replay's own
sources show one. It also clears a stored total from transcripts when it finds a seat they missed,
which `result.json` still names when the trial's files are withheld, and any stored total below what is
now known. The known amount becomes the largest of the stored one and
what the replay reads, except for a self-hosted agent or a stored copy of a token-price estimate. A
regrade of a team trial follows the same rule on every lane.
`task_history.read_attempt` hands ingest the hub's usage and no summary of the traces, so a history import of
a team trial has a cost only when the hub's count covers the trial, and a known amount otherwise.

`_project_team_run` settles a run's cost, for a job whose config names the team harness (`runs_team`, which leaves out a launch from a package's own `start.sh`) or
whose ingest read a team trial. A trial identified as a team from stored seats or the original run
counts here too. It compares the gateway's reading (left out for a regrade, a grader's copy or no
readable trials), the job's previous cost, its stored trials' costs and Harbor's sum. The gateway's
reading, a previous gateway cost with no partial marker, and the trials' sum when every trial was read
and has a total can be the whole cost. Otherwise the job keeps the amount under
`_ge_partial_trial_cost`: pages read it as partial, and the retry limit
(`run_group_retries._retained_group_spend`) counts a retry's estimate when that is larger. Harbor's sum
is left out when it copies the seats' token-price estimates (`copied_row_cost`), and so is a previous
cost that does, unless the gateway metered it. A gateway reading of $0.00 is left out too, because the
gateway logs $0 for a call it has no price for; a self-hosted trial stores its metered $0 itself, and
the trials' sum carries it. A previous gateway cost of $0.00, which a run that lost its result keeps, is
no total while a trial has no cost. A job with no whole cost and no amount above $0.00 stores no cost,
and the limit counts a retry's estimate.
`_backfill_replayed_usage` does not follow this rule yet (TEAM-REPLAY-COST). A replay of a protected
receipt skips ingest and runs this instead: it makes the summary of a trial stored without one from its
traces, and leaves the row's cost as it is. Such a team trial can still show a token-price estimate
where the hub counted every call, or a total that misses seats. A team trial whose first read had no
files has a summary that holds only amounts (`missing_trajectory_inventory`). The replay adds its
traces and keeps the larger of the two known costs, and of each known token count, as partial, because
the row has no total. A cost neither read knew stays unknown.
Three limits: a replay that carries only `result.json` marks a whole hub total as partial, because
nothing stored shows that the hub counted every call. It also keeps a total that an older version took
from transcripts or the gateway when the hub knew of more, because the larger amount was not stored.
Harbor's sum counts as known although it holds token-price estimates when it cannot be shown to be a
copy: a seat or trial has no cost, a trial was not read, the seats' files are missing, or the run is a
regrade.
