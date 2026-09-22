---
type: architecture
title: "Run Submission and Durable Run Groups"
description: "Ownership of evaluation submission, frozen selections, leases, and retry lineage."
resource: "services/api/src/ge_api/services/run_groups.py"
tags: [architecture, okf, integrity]
timestamp: "2026-09-22T20:24:43Z"
status: stable
verified:
  by: "controller"
  at: "2026-09-22T20:24:43Z"
  method: "ticket 471 (2026-09-22): the sweep paragraph now says every unpurged job's runner-handle digests join the live set (`_live_handle_digests`, `_handle_digests` shared with the purged-job path); re-read against content_store_sweep.py (`live_root_digests`, `purged_job_manifest_digests`). Earlier: Ticket 457 part 3 (remove the local folder, 2026-09-22): the Retained job logs section now says a finished docker job's folder is removed, not kept, once its upload is verified and its `job_provider_phases` row is committed (`_ship_local_output`); added a route-level test citation alongside the existing service-level one. Re-read against job_logs.py (unchanged by this part) and service.py (`_ship_local_output`, `_remove_shipped_local_output`); API test_job_logs.py (60 passed) green, ruff and mypy clean. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): the \"Lane follows the source\" bullet now says a worker-local source whose retained folder is gone but was shipped (`LOCAL_SHIP_PHASE`) has `prepare_grading_retry` rebuild the one trial from the bucket (`_shipped_trial_dir`, the new `trial_subtree` in run_outputs.py) instead of refusing, rehashed under the same `bounded_tree_digest`/`source_evidence_digest` check the on-disk path already runs; `prepare_grading_retry` gained an optional `storage` parameter, unused when the folder is still local. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`, `grading_evidence_refusal`, `_local_regrade_evidence_digest` -- unchanged, its existing `trial.artifacts_digest` fallback already admits a shipped-but-not-local source) and run_outputs.py (`trial_subtree`). API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: ticket 455 web half (2026-09-21): the purge preview gained `counts` by lane and status, and Settings gained the admin-only Failed runs section; one sentence and one bullet added and re-read against services/run_purge.py (eligible_counts, preview_purge), routers/run_purge.py, schemas.py, web settings/failed-runs.tsx, settings-sections.ts and data/run-purge-client.ts; the filter locks while a purge runs (pre-PR review); purge suite 31 passed, web settings and client suites 26 passed. Earlier: PR 454 review round 3 (2026-09-21): the purge section now says the local folder must be named for the job's id and that the header totals are added in each job's commit, with no final totals step; re-read against services/run_purge.py (_local_target, _record_outcome, execute_purge); purge suite 30 passed. Earlier: PR 454 review round 2 (2026-09-21): the purge section now says a failed per-job commit is recorded at step `database` with its counts and the loop goes on, and that bytes removed before a failed local step are counted; `older_than_days` is bounded at 36500 in schemas.py; re-read against services/run_purge.py (execute_purge, _record_outcome, _purge_local_sync); purge suite 28 passed. Earlier: PR 454 review round 1 (2026-09-21): the Admin run purge section now says the query admits only `harbor_run` jobs and leaves out the source of an active regrade, that the job row is locked before the eligibility read, that a failed store close is logged, and that RunRead carries `purged_at`; re-read against services/run_purge.py, services/runs.py and schemas.py; purge suite 25 passed. Earlier: ticket 455 controller rework (2026-09-21): a purge keeps the rows and stamps `purged_at` (O1), where the lane deleted them; the Admin run purge section is rewritten and re-read against services/run_purge.py, routers/run_purge.py, routers/runs.py, services/runs.py and the migration; purge suite 16 passed. Earlier: PR 452 review round 3 (2026-09-21): the retry-estimate sentence now states the final calculation (per-source count in SQL, sources holding a trial left out, float-priced slots, rounded up to 8 places, fixed point); re-read against run_group_retries.py (the retry-state estimate, _slot_spend_or_zero) and schemas.py (the field serializer). Earlier: ticket 458 (2026-09-21): the operator retry response gained `skipped_reasons` and the retry-state gained `retryable_estimated_usd`; bullet added and re-read against run_group_retries.py (retry_run_group_failures, read_run_group_operator_retry_state, _refusal_code), routers/run_groups.py, schemas.py and web run-groups-table.tsx; API run-groups suite 170 and web runs/data suites 495 green. Earlier: ticket 457 controller rework (2026-09-21): read_job_logs gained a shipped-tree fallback for a local lane (`_shipped_log`, through `retained_log`); the earlier entry below saying it was unchanged is superseded. Re-read against job_logs.py (read_job_logs, _shipped_log, local_log). Earlier: ticket 457 (2026-09-20): the Retained job logs section now says read_job_logs is unchanged by the docker lane's new shipping (a finished job's folder can now be gone, so the local-lane read then has nothing left, a known gap this ticket does not fix); re-read against job_logs.py (read_job_logs, local_log unchanged). Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run submission and durable run groups are not touched by it and nothing this note documents changed. Earlier: PR 441 Codex security: the operator retry route now enforces the account ceiling on the replacements it creates, in a savepoint; bullet added and re-read against routers/run_groups.py and run_group_retries.replacement_estimates. Earlier: ticket 445 second half: the streamed-logs sentence now says the batch lanes' harbor.log.tail is read from the bucket by relayed_log_tail, not from a worker copy; re-read against job_logs.py. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 427 Codex r1 (2026-09-17T16:53:17Z): the image mapping, including approved source images, is frozen on the held job at submit and the worker probes only those digests' liveness at claim, never re-resolving; a claimed job still probing reports checking_images; then as before: ticket 427 (this PR): a gcpbatch run-group task whose refs are DB-mapped but liveness-unverified is held PENDING on a new SandboxPreflightPending marker (sandbox_preflight_pending_at, migration 427a1b2c3d4e; no wall-clock deadline, since the claim-time probe fails open within 30 s) instead of the submit request calling the registry liveness probe inline; merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: a run submitted against an unloaded or staged Studio target is no longer refused at submit time -- the worker's studio_admission now starts the load itself and holds the job with a visible \"loading <model>\" reason, admitting it once /v1/status reports it loaded; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 426 / PR 424 (2026-09-17T13:25:33Z): /jobs/{id}/logs treats a full-size relayed window as one that may start mid-file and drops its cut first line before scrubbing, so a VM image predating 414 layer 3 cannot leak a key's tail; job-logs suite 53 green; then as before: ticket 424 / PR 423 r4 (rebased onto #418, 2026-09-17T11:40:32Z): a fresh per-credential listing adds its own models, picks the BYOK route default and gates the route; stale and aging listings revalidate; the task-page and benchmark launch gates refuse a pick a fresh listing no longer names; web 968 passed, api credential-models 8 passed; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: ticket 421 (head 94c02964, 2026-09-16T23:38:27Z): the task workbench 'Set up a run' form (`EmptyRun`) now hands target selection to the shared AgentSelector; `useRunSetupController` exposes `setTarget` in place of pickAgent/pickModel/pickOptions and gates Run on `studioLoadRefusal`; submit path unchanged (`startConfiguredRun` on `selectedTargets`); workbench/run-setup suites green; then as before: PR 412: run-setup.tsx route and funding-route options read platformRouteLabel / byokRouteLabel from harness-routing ('OpenRouter · platform key', 'CheaperInference · <credential>') instead of 'Platform LiteLLM'; submission intent unchanged (web suite 1627 green); then as before: PR 410 review round 1: seven Codex findings fixed -- live Studio status refresh throttled per endpoint, unstamped RUNNING jobs charged conservatively, terminal_status/quota-wait RUNNING rows excluded from used lanes, admission candidates share store.claim's readiness predicate, n_concurrent_trials excluded from duplicate-submission intent and stripped on retry/clone (jobs.py, run_group_retries.py), runner-wide concurrency cap joins the reservation min, a partial-refresh commit failure also fails the job (worker + API suites red then green per finding); then as before: studio-load layer 3: Studio lane admission section added; store.claim gained exclude_job_ids, wired into the local/remote claim loop and the AWS ranked admission (worker suite + API self-hosted/studio-control suites red then green); then as before: attested 2026-09-16: studio-load layer 2 added a launcher-side load gate (benchmark-run-launcher.tsx) reading the endpoint list before submit; run submission ownership and lineage are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: PR 397 r7: one bounded_tree_digest for admission, worker retention and the pre-launch rehash; worker-local eligibility needs a host-visible tree or a retained digest; API and worker suites green; then as before: PR 397 r6: the worker records retained evidence digests for every worker-local lane (gke included) so a regrade resolves when the API cannot see the worker path; worker durability test green; then as before: PR 397 r5: regrade lineage root walk is untruncated and refuses cycles (retry 409, detail reason); forty-hop and cyclic lineage tests green; then as before: PR 397 r4: manifest bound charges JSON-escaped paths; retry response reports the stored lineage edge; core and jobs API suites green; then as before: web judge pick to reviewed selectors is one rule (judgeSelectionEnvironment) shared by launch and trial regrade; launcher and trial-review vitest suites green; then as before: trial-level regrade opened to any retained trial on any lane (judge selectors, cas regrade for Batch sources, active-replacement gate); API regrade suites and worker durability green; then as before: ticket 415: sandbox.disk_gb per-launch boot disk on jobs and run groups; then as before; then as before: PR 391 r3: admission re-enumerates with the launching credential when the sibling key is rejected; then as before; then as before: launch-options layer 3 restacked on PR 387 r5; then as before; then as before: PR 387 r5: one spelled_scalar rule for admission and digests; int options bounded by policy int_range; then as before; then as before: PR 387 r4: digest option normalisation is a fixed JSON rule, not option discovery; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r2: launch options admitted on one exact target too (browser walkthrough gap); API suites green; then as before: PR 387 r1: canonical run intent folds the effort alias into the digest; replay test green; then as before: launch-options layer 2: agent_options generic admission, model_effort alias, digest omission; API suites green; then as before: PR 384 CI: run_groups.py digest and snapshot changes reviewed against this architecture; timestamp refreshed for FRS-003; then as before: agent reasoning effort: provider-row kwarg into agents[].kwargs; api/core/web suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Combined PR345 image staging, PR346 native credential choice, PR347 retained log masking, and PR348 price/canonical-result/stale-activation fixes. Focused core/API/worker/web and migration checks passed; no live deployment acceptance is claimed. Earlier (main): Ticket 461 (2026-09-22): gateway-route rows carry the submitter's own cap (`users.max_spend_per_run_usd`, NULL is none) instead of the launch estimate; every retry, regrade and run-group replacement reads the submitter's cap as it stands when it is built. Read against `jobs.py`, `run_group_retries.py` and the 461 migration. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): the \"Lane follows the source\" bullet now says a worker-local source whose retained folder is gone but was shipped (`LOCAL_SHIP_PHASE`) has `prepare_grading_retry` rebuild the one trial from the bucket (`_shipped_trial_dir`, the new `trial_subtree` in run_outputs.py) instead of refusing, rehashed under the same `bounded_tree_digest`/`source_evidence_digest` check the on-disk path already runs; `prepare_grading_retry` gained an optional `storage` parameter, unused when the folder is still local. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`, `grading_evidence_refusal`, `_local_regrade_evidence_digest` -- unchanged, its existing `trial.artifacts_digest` fallback already admits a shipped-but-not-local source) and run_outputs.py (`trial_subtree`). API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: ticket 455 web half (2026-09-21): the purge preview gained `counts` by lane and status, and Settings gained the admin-only Failed runs section; one sentence and one bullet added and re-read against services/run_purge.py (eligible_counts, preview_purge), routers/run_purge.py, schemas.py, web settings/failed-runs.tsx, settings-sections.ts and data/run-purge-client.ts; the filter locks while a purge runs (pre-PR review); purge suite 31 passed, web settings and client suites 26 passed. Earlier: PR 454 review round 3 (2026-09-21): the purge section now says the local folder must be named for the job's id and that the header totals are added in each job's commit, with no final totals step; re-read against services/run_purge.py (_local_target, _record_outcome, execute_purge); purge suite 30 passed. Earlier: PR 454 review round 2 (2026-09-21): the purge section now says a failed per-job commit is recorded at step `database` with its counts and the loop goes on, and that bytes removed before a failed local step are counted; `older_than_days` is bounded at 36500 in schemas.py; re-read against services/run_purge.py (execute_purge, _record_outcome, _purge_local_sync); purge suite 28 passed. Earlier: PR 454 review round 1 (2026-09-21): the Admin run purge section now says the query admits only `harbor_run` jobs and leaves out the source of an active regrade, that the job row is locked before the eligibility read, that a failed store close is logged, and that RunRead carries `purged_at`; re-read against services/run_purge.py, services/runs.py and schemas.py; purge suite 25 passed. Earlier: ticket 455 controller rework (2026-09-21): a purge keeps the rows and stamps `purged_at` (O1), where the lane deleted them; the Admin run purge section is rewritten and re-read against services/run_purge.py, routers/run_purge.py, routers/runs.py, services/runs.py and the migration; purge suite 16 passed. Earlier: PR 452 review round 3 (2026-09-21): the retry-estimate sentence now states the final calculation (per-source count in SQL, sources holding a trial left out, float-priced slots, rounded up to 8 places, fixed point); re-read against run_group_retries.py (the retry-state estimate, _slot_spend_or_zero) and schemas.py (the field serializer). Earlier: ticket 458 (2026-09-21): the operator retry response gained `skipped_reasons` and the retry-state gained `retryable_estimated_usd`; bullet added and re-read against run_group_retries.py (retry_run_group_failures, read_run_group_operator_retry_state, _refusal_code), routers/run_groups.py, schemas.py and web run-groups-table.tsx; API run-groups suite 170 and web runs/data suites 495 green. Earlier: ticket 457 controller rework (2026-09-21): read_job_logs gained a shipped-tree fallback for a local lane (`_shipped_log`, through `retained_log`); the earlier entry below saying it was unchanged is superseded. Re-read against job_logs.py (read_job_logs, _shipped_log, local_log). Earlier: ticket 457 (2026-09-20): the Retained job logs section now says read_job_logs is unchanged by the docker lane's new shipping (a finished job's folder can now be gone, so the local-lane read then has nothing left, a known gap this ticket does not fix); re-read against job_logs.py (read_job_logs, local_log unchanged). Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run submission and durable run groups are not touched by it and nothing this note documents changed. Earlier: PR 441 Codex security: the operator retry route now enforces the account ceiling on the replacements it creates, in a savepoint; bullet added and re-read against routers/run_groups.py and run_group_retries.replacement_estimates. Earlier: ticket 445 second half: the streamed-logs sentence now says the batch lanes' harbor.log.tail is read from the bucket by relayed_log_tail, not from a worker copy; re-read against job_logs.py. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 427 Codex r1 (2026-09-17T16:53:17Z): the image mapping, including approved source images, is frozen on the held job at submit and the worker probes only those digests' liveness at claim, never re-resolving; a claimed job still probing reports checking_images; then as before: ticket 427 (this PR): a gcpbatch run-group task whose refs are DB-mapped but liveness-unverified is held PENDING on a new SandboxPreflightPending marker (sandbox_preflight_pending_at, migration 427a1b2c3d4e; no wall-clock deadline, since the claim-time probe fails open within 30 s) instead of the submit request calling the registry liveness probe inline; merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: a run submitted against an unloaded or staged Studio target is no longer refused at submit time -- the worker's studio_admission now starts the load itself and holds the job with a visible \"loading <model>\" reason, admitting it once /v1/status reports it loaded; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 426 / PR 424 (2026-09-17T13:25:33Z): /jobs/{id}/logs treats a full-size relayed window as one that may start mid-file and drops its cut first line before scrubbing, so a VM image predating 414 layer 3 cannot leak a key's tail; job-logs suite 53 green; then as before: ticket 424 / PR 423 r4 (rebased onto #418, 2026-09-17T11:40:32Z): a fresh per-credential listing adds its own models, picks the BYOK route default and gates the route; stale and aging listings revalidate; the task-page and benchmark launch gates refuse a pick a fresh listing no longer names; web 968 passed, api credential-models 8 passed; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: ticket 421 (head 94c02964, 2026-09-16T23:38:27Z): the task workbench 'Set up a run' form (`EmptyRun`) now hands target selection to the shared AgentSelector; `useRunSetupController` exposes `setTarget` in place of pickAgent/pickModel/pickOptions and gates Run on `studioLoadRefusal`; submit path unchanged (`startConfiguredRun` on `selectedTargets`); workbench/run-setup suites green; then as before: PR 412: run-setup.tsx route and funding-route options read platformRouteLabel / byokRouteLabel from harness-routing ('OpenRouter · platform key', 'CheaperInference · <credential>') instead of 'Platform LiteLLM'; submission intent unchanged (web suite 1627 green); then as before: PR 410 review round 1: seven Codex findings fixed -- live Studio status refresh throttled per endpoint, unstamped RUNNING jobs charged conservatively, terminal_status/quota-wait RUNNING rows excluded from used lanes, admission candidates share store.claim's readiness predicate, n_concurrent_trials excluded from duplicate-submission intent and stripped on retry/clone (jobs.py, run_group_retries.py), runner-wide concurrency cap joins the reservation min, a partial-refresh commit failure also fails the job (worker + API suites red then green per finding); then as before: studio-load layer 3: Studio lane admission section added; store.claim gained exclude_job_ids, wired into the local/remote claim loop and the AWS ranked admission (worker suite + API self-hosted/studio-control suites red then green); then as before: attested 2026-09-16: studio-load layer 2 added a launcher-side load gate (benchmark-run-launcher.tsx) reading the endpoint list before submit; run submission ownership and lineage are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: PR 397 r7: one bounded_tree_digest for admission, worker retention and the pre-launch rehash; worker-local eligibility needs a host-visible tree or a retained digest; API and worker suites green; then as before: PR 397 r6: the worker records retained evidence digests for every worker-local lane (gke included) so a regrade resolves when the API cannot see the worker path; worker durability test green; then as before: PR 397 r5: regrade lineage root walk is untruncated and refuses cycles (retry 409, detail reason); forty-hop and cyclic lineage tests green; then as before: PR 397 r4: manifest bound charges JSON-escaped paths; retry response reports the stored lineage edge; core and jobs API suites green; then as before: web judge pick to reviewed selectors is one rule (judgeSelectionEnvironment) shared by launch and trial regrade; launcher and trial-review vitest suites green; then as before: trial-level regrade opened to any retained trial on any lane (judge selectors, cas regrade for Batch sources, active-replacement gate); API regrade suites and worker durability green; then as before: ticket 415: sandbox.disk_gb per-launch boot disk on jobs and run groups; then as before; then as before: PR 391 r3: admission re-enumerates with the launching credential when the sibling key is rejected; then as before; then as before: launch-options layer 3 restacked on PR 387 r5; then as before; then as before: PR 387 r5: one spelled_scalar rule for admission and digests; int options bounded by policy int_range; then as before; then as before: PR 387 r4: digest option normalisation is a fixed JSON rule, not option discovery; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r2: launch options admitted on one exact target too (browser walkthrough gap); API suites green; then as before: PR 387 r1: canonical run intent folds the effort alias into the digest; replay test green; then as before: launch-options layer 2: agent_options generic admission, model_effort alias, digest omission; API suites green; then as before: PR 384 CI: run_groups.py digest and snapshot changes reviewed against this architecture; timestamp refreshed for FRS-003; then as before: agent reasoning effort: provider-row kwarg into agents[].kwargs; api/core/web suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Combined PR345 image staging, PR346 native credential choice, PR347 retained log masking, and PR348 price/canonical-result/stale-activation fixes. Focused core/API/worker/web and migration checks passed; no live deployment acceptance is claimed. Earlier (main): ticket 462 (2026-09-22): re-read against job_env.py and schemas.py -- AgyModelJobEnvSelectors now validates REWARDKIT_MODEL by shape and derives AGY_MODEL_EFFORT from the slug's suffix instead of a frozen per-slug table; this note's REWARDKIT_JUDGE/effort_agent_kwarg description (codex is the kwarg example; agy has none) is unaffected. Ticket 457 (regrade reads the bucket, 2026-09-22): the \"Lane follows the source\" bullet now says a worker-local source whose retained folder is gone but was shipped (`LOCAL_SHIP_PHASE`) has `prepare_grading_retry` rebuild the one trial from the bucket (`_shipped_trial_dir`, the new `trial_subtree` in run_outputs.py) instead of refusing, rehashed under the same `bounded_tree_digest`/`source_evidence_digest` check the on-disk path already runs; `prepare_grading_retry` gained an optional `storage` parameter, unused when the folder is still local. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`, `grading_evidence_refusal`, `_local_regrade_evidence_digest` -- unchanged, its existing `trial.artifacts_digest` fallback already admits a shipped-but-not-local source) and run_outputs.py (`trial_subtree`). API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: ticket 455 web half (2026-09-21): the purge preview gained `counts` by lane and status, and Settings gained the admin-only Failed runs section; one sentence and one bullet added and re-read against services/run_purge.py (eligible_counts, preview_purge), routers/run_purge.py, schemas.py, web settings/failed-runs.tsx, settings-sections.ts and data/run-purge-client.ts; the filter locks while a purge runs (pre-PR review); purge suite 31 passed, web settings and client suites 26 passed. Earlier: PR 454 review round 3 (2026-09-21): the purge section now says the local folder must be named for the job's id and that the header totals are added in each job's commit, with no final totals step; re-read against services/run_purge.py (_local_target, _record_outcome, execute_purge); purge suite 30 passed. Earlier: PR 454 review round 2 (2026-09-21): the purge section now says a failed per-job commit is recorded at step `database` with its counts and the loop goes on, and that bytes removed before a failed local step are counted; `older_than_days` is bounded at 36500 in schemas.py; re-read against services/run_purge.py (execute_purge, _record_outcome, _purge_local_sync); purge suite 28 passed. Earlier: PR 454 review round 1 (2026-09-21): the Admin run purge section now says the query admits only `harbor_run` jobs and leaves out the source of an active regrade, that the job row is locked before the eligibility read, that a failed store close is logged, and that RunRead carries `purged_at`; re-read against services/run_purge.py, services/runs.py and schemas.py; purge suite 25 passed. Earlier: ticket 455 controller rework (2026-09-21): a purge keeps the rows and stamps `purged_at` (O1), where the lane deleted them; the Admin run purge section is rewritten and re-read against services/run_purge.py, routers/run_purge.py, routers/runs.py, services/runs.py and the migration; purge suite 16 passed. Earlier: PR 452 review round 3 (2026-09-21): the retry-estimate sentence now states the final calculation (per-source count in SQL, sources holding a trial left out, float-priced slots, rounded up to 8 places, fixed point); re-read against run_group_retries.py (the retry-state estimate, _slot_spend_or_zero) and schemas.py (the field serializer). Earlier: ticket 458 (2026-09-21): the operator retry response gained `skipped_reasons` and the retry-state gained `retryable_estimated_usd`; bullet added and re-read against run_group_retries.py (retry_run_group_failures, read_run_group_operator_retry_state, _refusal_code), routers/run_groups.py, schemas.py and web run-groups-table.tsx; API run-groups suite 170 and web runs/data suites 495 green. Earlier: ticket 457 controller rework (2026-09-21): read_job_logs gained a shipped-tree fallback for a local lane (`_shipped_log`, through `retained_log`); the earlier entry below saying it was unchanged is superseded. Re-read against job_logs.py (read_job_logs, _shipped_log, local_log). Earlier: ticket 457 (2026-09-20): the Retained job logs section now says read_job_logs is unchanged by the docker lane's new shipping (a finished job's folder can now be gone, so the local-lane read then has nothing left, a known gap this ticket does not fix); re-read against job_logs.py (read_job_logs, local_log unchanged). Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run submission and durable run groups are not touched by it and nothing this note documents changed. Earlier: PR 441 Codex security: the operator retry route now enforces the account ceiling on the replacements it creates, in a savepoint; bullet added and re-read against routers/run_groups.py and run_group_retries.replacement_estimates. Earlier: ticket 445 second half: the streamed-logs sentence now says the batch lanes' harbor.log.tail is read from the bucket by relayed_log_tail, not from a worker copy; re-read against job_logs.py. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 427 Codex r1 (2026-09-17T16:53:17Z): the image mapping, including approved source images, is frozen on the held job at submit and the worker probes only those digests' liveness at claim, never re-resolving; a claimed job still probing reports checking_images; then as before: ticket 427 (this PR): a gcpbatch run-group task whose refs are DB-mapped but liveness-unverified is held PENDING on a new SandboxPreflightPending marker (sandbox_preflight_pending_at, migration 427a1b2c3d4e; no wall-clock deadline, since the claim-time probe fails open within 30 s) instead of the submit request calling the registry liveness probe inline; merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: a run submitted against an unloaded or staged Studio target is no longer refused at submit time -- the worker's studio_admission now starts the load itself and holds the job with a visible \"loading <model>\" reason, admitting it once /v1/status reports it loaded; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 426 / PR 424 (2026-09-17T13:25:33Z): /jobs/{id}/logs treats a full-size relayed window as one that may start mid-file and drops its cut first line before scrubbing, so a VM image predating 414 layer 3 cannot leak a key's tail; job-logs suite 53 green; then as before: ticket 424 / PR 423 r4 (rebased onto #418, 2026-09-17T11:40:32Z): a fresh per-credential listing adds its own models, picks the BYOK route default and gates the route; stale and aging listings revalidate; the task-page and benchmark launch gates refuse a pick a fresh listing no longer names; web 968 passed, api credential-models 8 passed; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: ticket 421 (head 94c02964, 2026-09-16T23:38:27Z): the task workbench 'Set up a run' form (`EmptyRun`) now hands target selection to the shared AgentSelector; `useRunSetupController` exposes `setTarget` in place of pickAgent/pickModel/pickOptions and gates Run on `studioLoadRefusal`; submit path unchanged (`startConfiguredRun` on `selectedTargets`); workbench/run-setup suites green; then as before: PR 412: run-setup.tsx route and funding-route options read platformRouteLabel / byokRouteLabel from harness-routing ('OpenRouter · platform key', 'CheaperInference · <credential>') instead of 'Platform LiteLLM'; submission intent unchanged (web suite 1627 green); then as before: PR 410 review round 1: seven Codex findings fixed -- live Studio status refresh throttled per endpoint, unstamped RUNNING jobs charged conservatively, terminal_status/quota-wait RUNNING rows excluded from used lanes, admission candidates share store.claim's readiness predicate, n_concurrent_trials excluded from duplicate-submission intent and stripped on retry/clone (jobs.py, run_group_retries.py), runner-wide concurrency cap joins the reservation min, a partial-refresh commit failure also fails the job (worker + API suites red then green per finding); then as before: studio-load layer 3: Studio lane admission section added; store.claim gained exclude_job_ids, wired into the local/remote claim loop and the AWS ranked admission (worker suite + API self-hosted/studio-control suites red then green); then as before: attested 2026-09-16: studio-load layer 2 added a launcher-side load gate (benchmark-run-launcher.tsx) reading the endpoint list before submit; run submission ownership and lineage are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: PR 397 r7: one bounded_tree_digest for admission, worker retention and the pre-launch rehash; worker-local eligibility needs a host-visible tree or a retained digest; API and worker suites green; then as before: PR 397 r6: the worker records retained evidence digests for every worker-local lane (gke included) so a regrade resolves when the API cannot see the worker path; worker durability test green; then as before: PR 397 r5: regrade lineage root walk is untruncated and refuses cycles (retry 409, detail reason); forty-hop and cyclic lineage tests green; then as before: PR 397 r4: manifest bound charges JSON-escaped paths; retry response reports the stored lineage edge; core and jobs API suites green; then as before: web judge pick to reviewed selectors is one rule (judgeSelectionEnvironment) shared by launch and trial regrade; launcher and trial-review vitest suites green; then as before: trial-level regrade opened to any retained trial on any lane (judge selectors, cas regrade for Batch sources, active-replacement gate); API regrade suites and worker durability green; then as before: ticket 415: sandbox.disk_gb per-launch boot disk on jobs and run groups; then as before; then as before: PR 391 r3: admission re-enumerates with the launching credential when the sibling key is rejected; then as before; then as before: launch-options layer 3 restacked on PR 387 r5; then as before; then as before: PR 387 r5: one spelled_scalar rule for admission and digests; int options bounded by policy int_range; then as before; then as before: PR 387 r4: digest option normalisation is a fixed JSON rule, not option discovery; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r2: launch options admitted on one exact target too (browser walkthrough gap); API suites green; then as before: PR 387 r1: canonical run intent folds the effort alias into the digest; replay test green; then as before: launch-options layer 2: agent_options generic admission, model_effort alias, digest omission; API suites green; then as before: PR 384 CI: run_groups.py digest and snapshot changes reviewed against this architecture; timestamp refreshed for FRS-003; then as before: agent reasoning effort: provider-row kwarg into agents[].kwargs; api/core/web suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Combined PR345 image staging, PR346 native credential choice, PR347 retained log masking, and PR348 price/canonical-result/stale-activation fixes. Focused core/API/worker/web and migration checks passed; no live deployment acceptance is claimed. Earlier (main): Ticket 461 (2026-09-22): gateway-route rows carry the submitter's own cap (`users.max_spend_per_run_usd`, NULL is none) instead of the launch estimate; every retry, regrade and run-group replacement reads the submitter's cap as it stands when it is built. Read against `jobs.py`, `run_group_retries.py` and the 461 migration. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): the \"Lane follows the source\" bullet now says a worker-local source whose retained folder is gone but was shipped (`LOCAL_SHIP_PHASE`) has `prepare_grading_retry` rebuild the one trial from the bucket (`_shipped_trial_dir`, the new `trial_subtree` in run_outputs.py) instead of refusing, rehashed under the same `bounded_tree_digest`/`source_evidence_digest` check the on-disk path already runs; `prepare_grading_retry` gained an optional `storage` parameter, unused when the folder is still local. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`, `grading_evidence_refusal`, `_local_regrade_evidence_digest` -- unchanged, its existing `trial.artifacts_digest` fallback already admits a shipped-but-not-local source) and run_outputs.py (`trial_subtree`). API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: ticket 455 web half (2026-09-21): the purge preview gained `counts` by lane and status, and Settings gained the admin-only Failed runs section; one sentence and one bullet added and re-read against services/run_purge.py (eligible_counts, preview_purge), routers/run_purge.py, schemas.py, web settings/failed-runs.tsx, settings-sections.ts and data/run-purge-client.ts; the filter locks while a purge runs (pre-PR review); purge suite 31 passed, web settings and client suites 26 passed. Earlier: PR 454 review round 3 (2026-09-21): the purge section now says the local folder must be named for the job's id and that the header totals are added in each job's commit, with no final totals step; re-read against services/run_purge.py (_local_target, _record_outcome, execute_purge); purge suite 30 passed. Earlier: PR 454 review round 2 (2026-09-21): the purge section now says a failed per-job commit is recorded at step `database` with its counts and the loop goes on, and that bytes removed before a failed local step are counted; `older_than_days` is bounded at 36500 in schemas.py; re-read against services/run_purge.py (execute_purge, _record_outcome, _purge_local_sync); purge suite 28 passed. Earlier: PR 454 review round 1 (2026-09-21): the Admin run purge section now says the query admits only `harbor_run` jobs and leaves out the source of an active regrade, that the job row is locked before the eligibility read, that a failed store close is logged, and that RunRead carries `purged_at`; re-read against services/run_purge.py, services/runs.py and schemas.py; purge suite 25 passed. Earlier: ticket 455 controller rework (2026-09-21): a purge keeps the rows and stamps `purged_at` (O1), where the lane deleted them; the Admin run purge section is rewritten and re-read against services/run_purge.py, routers/run_purge.py, routers/runs.py, services/runs.py and the migration; purge suite 16 passed. Earlier: PR 452 review round 3 (2026-09-21): the retry-estimate sentence now states the final calculation (per-source count in SQL, sources holding a trial left out, float-priced slots, rounded up to 8 places, fixed point); re-read against run_group_retries.py (the retry-state estimate, _slot_spend_or_zero) and schemas.py (the field serializer). Earlier: ticket 458 (2026-09-21): the operator retry response gained `skipped_reasons` and the retry-state gained `retryable_estimated_usd`; bullet added and re-read against run_group_retries.py (retry_run_group_failures, read_run_group_operator_retry_state, _refusal_code), routers/run_groups.py, schemas.py and web run-groups-table.tsx; API run-groups suite 170 and web runs/data suites 495 green. Earlier: ticket 457 controller rework (2026-09-21): read_job_logs gained a shipped-tree fallback for a local lane (`_shipped_log`, through `retained_log`); the earlier entry below saying it was unchanged is superseded. Re-read against job_logs.py (read_job_logs, _shipped_log, local_log). Earlier: ticket 457 (2026-09-20): the Retained job logs section now says read_job_logs is unchanged by the docker lane's new shipping (a finished job's folder can now be gone, so the local-lane read then has nothing left, a known gap this ticket does not fix); re-read against job_logs.py (read_job_logs, local_log unchanged). Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run submission and durable run groups are not touched by it and nothing this note documents changed. Earlier: PR 441 Codex security: the operator retry route now enforces the account ceiling on the replacements it creates, in a savepoint; bullet added and re-read against routers/run_groups.py and run_group_retries.replacement_estimates. Earlier: ticket 445 second half: the streamed-logs sentence now says the batch lanes' harbor.log.tail is read from the bucket by relayed_log_tail, not from a worker copy; re-read against job_logs.py. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 427 Codex r1 (2026-09-17T16:53:17Z): the image mapping, including approved source images, is frozen on the held job at submit and the worker probes only those digests' liveness at claim, never re-resolving; a claimed job still probing reports checking_images; then as before: ticket 427 (this PR): a gcpbatch run-group task whose refs are DB-mapped but liveness-unverified is held PENDING on a new SandboxPreflightPending marker (sandbox_preflight_pending_at, migration 427a1b2c3d4e; no wall-clock deadline, since the claim-time probe fails open within 30 s) instead of the submit request calling the registry liveness probe inline; merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: a run submitted against an unloaded or staged Studio target is no longer refused at submit time -- the worker's studio_admission now starts the load itself and holds the job with a visible \"loading <model>\" reason, admitting it once /v1/status reports it loaded; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 426 / PR 424 (2026-09-17T13:25:33Z): /jobs/{id}/logs treats a full-size relayed window as one that may start mid-file and drops its cut first line before scrubbing, so a VM image predating 414 layer 3 cannot leak a key's tail; job-logs suite 53 green; then as before: ticket 424 / PR 423 r4 (rebased onto #418, 2026-09-17T11:40:32Z): a fresh per-credential listing adds its own models, picks the BYOK route default and gates the route; stale and aging listings revalidate; the task-page and benchmark launch gates refuse a pick a fresh listing no longer names; web 968 passed, api credential-models 8 passed; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: ticket 421 (head 94c02964, 2026-09-16T23:38:27Z): the task workbench 'Set up a run' form (`EmptyRun`) now hands target selection to the shared AgentSelector; `useRunSetupController` exposes `setTarget` in place of pickAgent/pickModel/pickOptions and gates Run on `studioLoadRefusal`; submit path unchanged (`startConfiguredRun` on `selectedTargets`); workbench/run-setup suites green; then as before: PR 412: run-setup.tsx route and funding-route options read platformRouteLabel / byokRouteLabel from harness-routing ('OpenRouter · platform key', 'CheaperInference · <credential>') instead of 'Platform LiteLLM'; submission intent unchanged (web suite 1627 green); then as before: PR 410 review round 1: seven Codex findings fixed -- live Studio status refresh throttled per endpoint, unstamped RUNNING jobs charged conservatively, terminal_status/quota-wait RUNNING rows excluded from used lanes, admission candidates share store.claim's readiness predicate, n_concurrent_trials excluded from duplicate-submission intent and stripped on retry/clone (jobs.py, run_group_retries.py), runner-wide concurrency cap joins the reservation min, a partial-refresh commit failure also fails the job (worker + API suites red then green per finding); then as before: studio-load layer 3: Studio lane admission section added; store.claim gained exclude_job_ids, wired into the local/remote claim loop and the AWS ranked admission (worker suite + API self-hosted/studio-control suites red then green); then as before: attested 2026-09-16: studio-load layer 2 added a launcher-side load gate (benchmark-run-launcher.tsx) reading the endpoint list before submit; run submission ownership and lineage are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: PR 397 r7: one bounded_tree_digest for admission, worker retention and the pre-launch rehash; worker-local eligibility needs a host-visible tree or a retained digest; API and worker suites green; then as before: PR 397 r6: the worker records retained evidence digests for every worker-local lane (gke included) so a regrade resolves when the API cannot see the worker path; worker durability test green; then as before: PR 397 r5: regrade lineage root walk is untruncated and refuses cycles (retry 409, detail reason); forty-hop and cyclic lineage tests green; then as before: PR 397 r4: manifest bound charges JSON-escaped paths; retry response reports the stored lineage edge; core and jobs API suites green; then as before: web judge pick to reviewed selectors is one rule (judgeSelectionEnvironment) shared by launch and trial regrade; launcher and trial-review vitest suites green; then as before: trial-level regrade opened to any retained trial on any lane (judge selectors, cas regrade for Batch sources, active-replacement gate); API regrade suites and worker durability green; then as before: ticket 415: sandbox.disk_gb per-launch boot disk on jobs and run groups; then as before; then as before: PR 391 r3: admission re-enumerates with the launching credential when the sibling key is rejected; then as before; then as before: launch-options layer 3 restacked on PR 387 r5; then as before; then as before: PR 387 r5: one spelled_scalar rule for admission and digests; int options bounded by policy int_range; then as before; then as before: PR 387 r4: digest option normalisation is a fixed JSON rule, not option discovery; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r2: launch options admitted on one exact target too (browser walkthrough gap); API suites green; then as before: PR 387 r1: canonical run intent folds the effort alias into the digest; replay test green; then as before: launch-options layer 2: agent_options generic admission, model_effort alias, digest omission; API suites green; then as before: PR 384 CI: run_groups.py digest and snapshot changes reviewed against this architecture; timestamp refreshed for FRS-003; then as before: agent reasoning effort: provider-row kwarg into agents[].kwargs; api/core/web suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Combined PR345 image staging, PR346 native credential choice, PR347 retained log masking, and PR348 price/canonical-result/stale-activation fixes. Focused core/API/worker/web and migration checks passed; no live deployment acceptance is claimed. Earlier (main): Ticket 457 part 3 (remove the local folder, 2026-09-22): the Retained job logs section now says a finished docker job's folder is removed, not kept, once its upload is verified and its `job_provider_phases` row is committed (`_ship_local_output`); added a route-level test citation alongside the existing service-level one. Re-read against job_logs.py (unchanged by this part) and service.py (`_ship_local_output`, `_remove_shipped_local_output`); API test_job_logs.py (60 passed) green, ruff and mypy clean. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): the \"Lane follows the source\" bullet now says a worker-local source whose retained folder is gone but was shipped (`LOCAL_SHIP_PHASE`) has `prepare_grading_retry` rebuild the one trial from the bucket (`_shipped_trial_dir`, the new `trial_subtree` in run_outputs.py) instead of refusing, rehashed under the same `bounded_tree_digest`/`source_evidence_digest` check the on-disk path already runs; `prepare_grading_retry` gained an optional `storage` parameter, unused when the folder is still local. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`, `grading_evidence_refusal`, `_local_regrade_evidence_digest` -- unchanged, its existing `trial.artifacts_digest` fallback already admits a shipped-but-not-local source) and run_outputs.py (`trial_subtree`). API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: ticket 455 web half (2026-09-21): the purge preview gained `counts` by lane and status, and Settings gained the admin-only Failed runs section; one sentence and one bullet added and re-read against services/run_purge.py (eligible_counts, preview_purge), routers/run_purge.py, schemas.py, web settings/failed-runs.tsx, settings-sections.ts and data/run-purge-client.ts; the filter locks while a purge runs (pre-PR review); purge suite 31 passed, web settings and client suites 26 passed. Earlier: PR 454 review round 3 (2026-09-21): the purge section now says the local folder must be named for the job's id and that the header totals are added in each job's commit, with no final totals step; re-read against services/run_purge.py (_local_target, _record_outcome, execute_purge); purge suite 30 passed. Earlier: PR 454 review round 2 (2026-09-21): the purge section now says a failed per-job commit is recorded at step `database` with its counts and the loop goes on, and that bytes removed before a failed local step are counted; `older_than_days` is bounded at 36500 in schemas.py; re-read against services/run_purge.py (execute_purge, _record_outcome, _purge_local_sync); purge suite 28 passed. Earlier: PR 454 review round 1 (2026-09-21): the Admin run purge section now says the query admits only `harbor_run` jobs and leaves out the source of an active regrade, that the job row is locked before the eligibility read, that a failed store close is logged, and that RunRead carries `purged_at`; re-read against services/run_purge.py, services/runs.py and schemas.py; purge suite 25 passed. Earlier: ticket 455 controller rework (2026-09-21): a purge keeps the rows and stamps `purged_at` (O1), where the lane deleted them; the Admin run purge section is rewritten and re-read against services/run_purge.py, routers/run_purge.py, routers/runs.py, services/runs.py and the migration; purge suite 16 passed. Earlier: PR 452 review round 3 (2026-09-21): the retry-estimate sentence now states the final calculation (per-source count in SQL, sources holding a trial left out, float-priced slots, rounded up to 8 places, fixed point); re-read against run_group_retries.py (the retry-state estimate, _slot_spend_or_zero) and schemas.py (the field serializer). Earlier: ticket 458 (2026-09-21): the operator retry response gained `skipped_reasons` and the retry-state gained `retryable_estimated_usd`; bullet added and re-read against run_group_retries.py (retry_run_group_failures, read_run_group_operator_retry_state, _refusal_code), routers/run_groups.py, schemas.py and web run-groups-table.tsx; API run-groups suite 170 and web runs/data suites 495 green. Earlier: ticket 457 controller rework (2026-09-21): read_job_logs gained a shipped-tree fallback for a local lane (`_shipped_log`, through `retained_log`); the earlier entry below saying it was unchanged is superseded. Re-read against job_logs.py (read_job_logs, _shipped_log, local_log). Earlier: ticket 457 (2026-09-20): the Retained job logs section now says read_job_logs is unchanged by the docker lane's new shipping (a finished job's folder can now be gone, so the local-lane read then has nothing left, a known gap this ticket does not fix); re-read against job_logs.py (read_job_logs, local_log unchanged). Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run submission and durable run groups are not touched by it and nothing this note documents changed. Earlier: PR 441 Codex security: the operator retry route now enforces the account ceiling on the replacements it creates, in a savepoint; bullet added and re-read against routers/run_groups.py and run_group_retries.replacement_estimates. Earlier: ticket 445 second half: the streamed-logs sentence now says the batch lanes' harbor.log.tail is read from the bucket by relayed_log_tail, not from a worker copy; re-read against job_logs.py. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 427 Codex r1 (2026-09-17T16:53:17Z): the image mapping, including approved source images, is frozen on the held job at submit and the worker probes only those digests' liveness at claim, never re-resolving; a claimed job still probing reports checking_images; then as before: ticket 427 (this PR): a gcpbatch run-group task whose refs are DB-mapped but liveness-unverified is held PENDING on a new SandboxPreflightPending marker (sandbox_preflight_pending_at, migration 427a1b2c3d4e; no wall-clock deadline, since the claim-time probe fails open within 30 s) instead of the submit request calling the registry liveness probe inline; merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: a run submitted against an unloaded or staged Studio target is no longer refused at submit time -- the worker's studio_admission now starts the load itself and holds the job with a visible \"loading <model>\" reason, admitting it once /v1/status reports it loaded; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 426 / PR 424 (2026-09-17T13:25:33Z): /jobs/{id}/logs treats a full-size relayed window as one that may start mid-file and drops its cut first line before scrubbing, so a VM image predating 414 layer 3 cannot leak a key's tail; job-logs suite 53 green; then as before: ticket 424 / PR 423 r4 (rebased onto #418, 2026-09-17T11:40:32Z): a fresh per-credential listing adds its own models, picks the BYOK route default and gates the route; stale and aging listings revalidate; the task-page and benchmark launch gates refuse a pick a fresh listing no longer names; web 968 passed, api credential-models 8 passed; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: ticket 421 (head 94c02964, 2026-09-16T23:38:27Z): the task workbench 'Set up a run' form (`EmptyRun`) now hands target selection to the shared AgentSelector; `useRunSetupController` exposes `setTarget` in place of pickAgent/pickModel/pickOptions and gates Run on `studioLoadRefusal`; submit path unchanged (`startConfiguredRun` on `selectedTargets`); workbench/run-setup suites green; then as before: PR 412: run-setup.tsx route and funding-route options read platformRouteLabel / byokRouteLabel from harness-routing ('OpenRouter · platform key', 'CheaperInference · <credential>') instead of 'Platform LiteLLM'; submission intent unchanged (web suite 1627 green); then as before: PR 410 review round 1: seven Codex findings fixed -- live Studio status refresh throttled per endpoint, unstamped RUNNING jobs charged conservatively, terminal_status/quota-wait RUNNING rows excluded from used lanes, admission candidates share store.claim's readiness predicate, n_concurrent_trials excluded from duplicate-submission intent and stripped on retry/clone (jobs.py, run_group_retries.py), runner-wide concurrency cap joins the reservation min, a partial-refresh commit failure also fails the job (worker + API suites red then green per finding); then as before: studio-load layer 3: Studio lane admission section added; store.claim gained exclude_job_ids, wired into the local/remote claim loop and the AWS ranked admission (worker suite + API self-hosted/studio-control suites red then green); then as before: attested 2026-09-16: studio-load layer 2 added a launcher-side load gate (benchmark-run-launcher.tsx) reading the endpoint list before submit; run submission ownership and lineage are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: PR 397 r7: one bounded_tree_digest for admission, worker retention and the pre-launch rehash; worker-local eligibility needs a host-visible tree or a retained digest; API and worker suites green; then as before: PR 397 r6: the worker records retained evidence digests for every worker-local lane (gke included) so a regrade resolves when the API cannot see the worker path; worker durability test green; then as before: PR 397 r5: regrade lineage root walk is untruncated and refuses cycles (retry 409, detail reason); forty-hop and cyclic lineage tests green; then as before: PR 397 r4: manifest bound charges JSON-escaped paths; retry response reports the stored lineage edge; core and jobs API suites green; then as before: web judge pick to reviewed selectors is one rule (judgeSelectionEnvironment) shared by launch and trial regrade; launcher and trial-review vitest suites green; then as before: trial-level regrade opened to any retained trial on any lane (judge selectors, cas regrade for Batch sources, active-replacement gate); API regrade suites and worker durability green; then as before: ticket 415: sandbox.disk_gb per-launch boot disk on jobs and run groups; then as before; then as before: PR 391 r3: admission re-enumerates with the launching credential when the sibling key is rejected; then as before; then as before: launch-options layer 3 restacked on PR 387 r5; then as before; then as before: PR 387 r5: one spelled_scalar rule for admission and digests; int options bounded by policy int_range; then as before; then as before: PR 387 r4: digest option normalisation is a fixed JSON rule, not option discovery; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r2: launch options admitted on one exact target too (browser walkthrough gap); API suites green; then as before: PR 387 r1: canonical run intent folds the effort alias into the digest; replay test green; then as before: launch-options layer 2: agent_options generic admission, model_effort alias, digest omission; API suites green; then as before: PR 384 CI: run_groups.py digest and snapshot changes reviewed against this architecture; timestamp refreshed for FRS-003; then as before: agent reasoning effort: provider-row kwarg into agents[].kwargs; api/core/web suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Combined PR345 image staging, PR346 native credential choice, PR347 retained log masking, and PR348 price/canonical-result/stale-activation fixes. Focused core/API/worker/web and migration checks passed; no live deployment acceptance is claimed. Earlier (main): Ticket 461 (2026-09-22): gateway-route rows carry the submitter's own cap (`users.max_spend_per_run_usd`, NULL is none) instead of the launch estimate; every retry, regrade and run-group replacement reads the submitter's cap as it stands when it is built. Read against `jobs.py`, `run_group_retries.py` and the 461 migration. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): the \"Lane follows the source\" bullet now says a worker-local source whose retained folder is gone but was shipped (`LOCAL_SHIP_PHASE`) has `prepare_grading_retry` rebuild the one trial from the bucket (`_shipped_trial_dir`, the new `trial_subtree` in run_outputs.py) instead of refusing, rehashed under the same `bounded_tree_digest`/`source_evidence_digest` check the on-disk path already runs; `prepare_grading_retry` gained an optional `storage` parameter, unused when the folder is still local. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`, `grading_evidence_refusal`, `_local_regrade_evidence_digest` -- unchanged, its existing `trial.artifacts_digest` fallback already admits a shipped-but-not-local source) and run_outputs.py (`trial_subtree`). API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: ticket 455 web half (2026-09-21): the purge preview gained `counts` by lane and status, and Settings gained the admin-only Failed runs section; one sentence and one bullet added and re-read against services/run_purge.py (eligible_counts, preview_purge), routers/run_purge.py, schemas.py, web settings/failed-runs.tsx, settings-sections.ts and data/run-purge-client.ts; the filter locks while a purge runs (pre-PR review); purge suite 31 passed, web settings and client suites 26 passed. Earlier: PR 454 review round 3 (2026-09-21): the purge section now says the local folder must be named for the job's id and that the header totals are added in each job's commit, with no final totals step; re-read against services/run_purge.py (_local_target, _record_outcome, execute_purge); purge suite 30 passed. Earlier: PR 454 review round 2 (2026-09-21): the purge section now says a failed per-job commit is recorded at step `database` with its counts and the loop goes on, and that bytes removed before a failed local step are counted; `older_than_days` is bounded at 36500 in schemas.py; re-read against services/run_purge.py (execute_purge, _record_outcome, _purge_local_sync); purge suite 28 passed. Earlier: PR 454 review round 1 (2026-09-21): the Admin run purge section now says the query admits only `harbor_run` jobs and leaves out the source of an active regrade, that the job row is locked before the eligibility read, that a failed store close is logged, and that RunRead carries `purged_at`; re-read against services/run_purge.py, services/runs.py and schemas.py; purge suite 25 passed. Earlier: ticket 455 controller rework (2026-09-21): a purge keeps the rows and stamps `purged_at` (O1), where the lane deleted them; the Admin run purge section is rewritten and re-read against services/run_purge.py, routers/run_purge.py, routers/runs.py, services/runs.py and the migration; purge suite 16 passed. Earlier: PR 452 review round 3 (2026-09-21): the retry-estimate sentence now states the final calculation (per-source count in SQL, sources holding a trial left out, float-priced slots, rounded up to 8 places, fixed point); re-read against run_group_retries.py (the retry-state estimate, _slot_spend_or_zero) and schemas.py (the field serializer). Earlier: ticket 458 (2026-09-21): the operator retry response gained `skipped_reasons` and the retry-state gained `retryable_estimated_usd`; bullet added and re-read against run_group_retries.py (retry_run_group_failures, read_run_group_operator_retry_state, _refusal_code), routers/run_groups.py, schemas.py and web run-groups-table.tsx; API run-groups suite 170 and web runs/data suites 495 green. Earlier: ticket 457 controller rework (2026-09-21): read_job_logs gained a shipped-tree fallback for a local lane (`_shipped_log`, through `retained_log`); the earlier entry below saying it was unchanged is superseded. Re-read against job_logs.py (read_job_logs, _shipped_log, local_log). Earlier: ticket 457 (2026-09-20): the Retained job logs section now says read_job_logs is unchanged by the docker lane's new shipping (a finished job's folder can now be gone, so the local-lane read then has nothing left, a known gap this ticket does not fix); re-read against job_logs.py (read_job_logs, local_log unchanged). Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- run submission and durable run groups are not touched by it and nothing this note documents changed. Earlier: PR 441 Codex security: the operator retry route now enforces the account ceiling on the replacements it creates, in a savepoint; bullet added and re-read against routers/run_groups.py and run_group_retries.replacement_estimates. Earlier: ticket 445 second half: the streamed-logs sentence now says the batch lanes' harbor.log.tail is read from the bucket by relayed_log_tail, not from a worker copy; re-read against job_logs.py. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 427 Codex r1 (2026-09-17T16:53:17Z): the image mapping, including approved source images, is frozen on the held job at submit and the worker probes only those digests' liveness at claim, never re-resolving; a claimed job still probing reports checking_images; then as before: ticket 427 (this PR): a gcpbatch run-group task whose refs are DB-mapped but liveness-unverified is held PENDING on a new SandboxPreflightPending marker (sandbox_preflight_pending_at, migration 427a1b2c3d4e; no wall-clock deadline, since the claim-time probe fails open within 30 s) instead of the submit request calling the registry liveness probe inline; merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: a run submitted against an unloaded or staged Studio target is no longer refused at submit time -- the worker's studio_admission now starts the load itself and holds the job with a visible \"loading <model>\" reason, admitting it once /v1/status reports it loaded; 420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; Ticket 424 follow-up (Codex security review, PR 423): POST /settings/credentials now refuses past Settings.max_credentials_per_user (default 20) active credentials per user, checked under the existing secret-registry advisory lock so two concurrent registrations at the cap cannot both succeed; services/api settings/credentials/credential_models_api suites 132 passed, ruff/mypy clean. ticket 426 / PR 424 (2026-09-17T13:25:33Z): /jobs/{id}/logs treats a full-size relayed window as one that may start mid-file and drops its cut first line before scrubbing, so a VM image predating 414 layer 3 cannot leak a key's tail; job-logs suite 53 green; then as before: ticket 424 / PR 423 r4 (rebased onto #418, 2026-09-17T11:40:32Z): a fresh per-credential listing adds its own models, picks the BYOK route default and gates the route; stale and aging listings revalidate; the task-page and benchmark launch gates refuse a pick a fresh listing no longer names; web 968 passed, api credential-models 8 passed; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: ticket 421 (head 94c02964, 2026-09-16T23:38:27Z): the task workbench 'Set up a run' form (`EmptyRun`) now hands target selection to the shared AgentSelector; `useRunSetupController` exposes `setTarget` in place of pickAgent/pickModel/pickOptions and gates Run on `studioLoadRefusal`; submit path unchanged (`startConfiguredRun` on `selectedTargets`); workbench/run-setup suites green; then as before: PR 412: run-setup.tsx route and funding-route options read platformRouteLabel / byokRouteLabel from harness-routing ('OpenRouter · platform key', 'CheaperInference · <credential>') instead of 'Platform LiteLLM'; submission intent unchanged (web suite 1627 green); then as before: PR 410 review round 1: seven Codex findings fixed -- live Studio status refresh throttled per endpoint, unstamped RUNNING jobs charged conservatively, terminal_status/quota-wait RUNNING rows excluded from used lanes, admission candidates share store.claim's readiness predicate, n_concurrent_trials excluded from duplicate-submission intent and stripped on retry/clone (jobs.py, run_group_retries.py), runner-wide concurrency cap joins the reservation min, a partial-refresh commit failure also fails the job (worker + API suites red then green per finding); then as before: studio-load layer 3: Studio lane admission section added; store.claim gained exclude_job_ids, wired into the local/remote claim loop and the AWS ranked admission (worker suite + API self-hosted/studio-control suites red then green); then as before: attested 2026-09-16: studio-load layer 2 added a launcher-side load gate (benchmark-run-launcher.tsx) reading the endpoint list before submit; run submission ownership and lineage are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: PR 397 r7: one bounded_tree_digest for admission, worker retention and the pre-launch rehash; worker-local eligibility needs a host-visible tree or a retained digest; API and worker suites green; then as before: PR 397 r6: the worker records retained evidence digests for every worker-local lane (gke included) so a regrade resolves when the API cannot see the worker path; worker durability test green; then as before: PR 397 r5: regrade lineage root walk is untruncated and refuses cycles (retry 409, detail reason); forty-hop and cyclic lineage tests green; then as before: PR 397 r4: manifest bound charges JSON-escaped paths; retry response reports the stored lineage edge; core and jobs API suites green; then as before: web judge pick to reviewed selectors is one rule (judgeSelectionEnvironment) shared by launch and trial regrade; launcher and trial-review vitest suites green; then as before: trial-level regrade opened to any retained trial on any lane (judge selectors, cas regrade for Batch sources, active-replacement gate); API regrade suites and worker durability green; then as before: ticket 415: sandbox.disk_gb per-launch boot disk on jobs and run groups; then as before; then as before: PR 391 r3: admission re-enumerates with the launching credential when the sibling key is rejected; then as before; then as before: launch-options layer 3 restacked on PR 387 r5; then as before; then as before: PR 387 r5: one spelled_scalar rule for admission and digests; int options bounded by policy int_range; then as before; then as before: PR 387 r4: digest option normalisation is a fixed JSON rule, not option discovery; then as before: PR 387 r3: exact-target bound options refused, loader failures are 409s, canonical digest coerces values and reads the sole target's harness; then as before: PR 387 r2: launch options admitted on one exact target too (browser walkthrough gap); API suites green; then as before: PR 387 r1: canonical run intent folds the effort alias into the digest; replay test green; then as before: launch-options layer 2: agent_options generic admission, model_effort alias, digest omission; API suites green; then as before: PR 384 CI: run_groups.py digest and snapshot changes reviewed against this architecture; timestamp refreshed for FRS-003; then as before: agent reasoning effort: provider-row kwarg into agents[].kwargs; api/core/web suites green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Combined PR345 image staging, PR346 native credential choice, PR347 retained log masking, and PR348 price/canonical-result/stale-activation fixes. Focused core/API/worker/web and migration checks passed; no live deployment acceptance is claimed."
  status: pass
covers:
  - "services/api/src/ge_api/services/job_logs.py"
  - "services/api/src/ge_api/services/job_log_redaction.py"
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/db/tables/__init__.py"
  - "services/api/src/ge_api/db/schema_revision.py"
  - "services/api/migrations/versions/20260911_job_log_redaction_contexts.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/worker/src/ge_worker/store.py"
  - "services/worker/src/ge_worker/studio_admission.py"
  - "services/api/src/ge_api/services/review.py"
  - "services/api/openapi.json"
  - "services/api/src/ge_api/db/tables/model_routes.py"
  - "services/api/src/ge_api/db/tables/gateway_routes.py"
  - "services/api/src/ge_api/services/run_group*.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/job_env.py"
  - "services/api/src/ge_api/services/task_runtime.py"
  - "services/api/src/ge_api/services/submission_eligibility.py"
  - "services/api/src/ge_api/services/sandbox*.py"
  - "services/api/src/ge_api/routers/run_groups.py"
  - "services/api/src/ge_api/routers/jobs.py"
  - "services/api/src/ge_api/routers/run_purge.py"
  - "services/api/src/ge_api/services/run_purge.py"
  - "services/api/src/ge_api/db/tables/run_groups.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "services/api/src/ge_api/db/tables/run_purges.py"
  - "services/api/migrations/versions/20260920_455_run_purges.py"
  - "packages/ge-core/src/ge_core/models/job_env.py"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - "packages/ge-core/src/ge_core/comparison_fingerprint.py"
  - "packages/ge-core/src/ge_core/harbor/lane_reservation.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/migrations/versions/20260918_445_operator_platform_failure_retry.py"
  - "web/src/components/trial-grading-retry-control.tsx"
  - "web/src/data/run-groups-client.ts"
  - "web/src/data/run-groups-hooks.ts"
  - "web/src/data/run-setup.ts"
  - "web/src/components/run-setup.tsx"
  - "web/src/app/(app)/runs/benchmark-run-launcher.tsx"
  - "web/src/app/(app)/runs/benchmark-runs.tsx"
  - "web/src/app/(app)/runs/run-groups-table.tsx"
  - "services/api/src/ge_api/services/content_store_sweep.py"
  - "services/api/src/ge_api/services/run_outputs.py"
  - "services/api/src/ge_api/cli.py"
  - "packages/ge-core/src/ge_core/ports/storage.py"
  - "packages/ge-core/src/ge_core/adapters/local_storage.py"
  - "packages/ge-core/src/ge_core/adapters/gcs_storage.py"
  - "packages/ge-core/src/ge_core/adapters/s3_storage.py"
---

# Run Submission and Durable Run Groups

## Implemented boundary (source checked 2026-09-05)

Benchmark task selection is prospective execution; Runs is retained history.
The frontend composes harness, model, judge, lane, and repetitions and submits
through the jobs or run-group API. Group creation resolves an explicit selection
against canonical dataset membership and persists the selected task identities,
target configuration, and logical attempt slots. It is not a mutable query that
silently picks different tasks when resumed.

API services check access, credentials, harness/model eligibility, sandbox
configuration, and lane readiness before accepting work. Draft approval copies
the bundle's parsed `runtime_image_policy` into the accepted immutable Task,
alongside its other runtime requirements. An on-demand source task can have an
empty image-reference list while retaining its `on_demand` policy. Persisted submissions
are claimed by the PostgreSQL worker under leases. A queued or provider-scheduled
job is not evidence that an agent has started or a model has answered.

The model-route tables retain admitted per-job targets, prices, credential
references, and catalog freshness. Gateway-route rows retain protocol, the submitter's
own per-run cap (`max_budget_usd`, NULL when they set none; 461), secret references, and
key-release state; plaintext keys remain in SecretStore. The launch estimate is metered
against the account ceiling and shown, and never caps the key.
These persisted contracts are consumed by launch and retry paths.

For an identical active CheaperInference BYOK submission, admission reconstructs
the gateway intent from that retained route before any provider catalog request.
The normal locked comparison still checks fanout, environment, credentials,
budget, and gateway identity before returning the active job. A new job instead
requires a fresh credential-scoped catalog whose model price was observed less
than 24 hours ago and no more than five minutes in the future.

## Retry and presentation

Logical attempt slots and physical executions are separate. Retrying a permitted
failed slice preserves its predecessor and records replacement lineage; current
execution is an authority marker, not a successful-outcome marker. Retry count
and spend authority are explicit and bounded. Valid low scores are not repaired
by infrastructure retries.

The group exposes job progress separately from trial outcomes. UI clients must
not add failed counts across those axes. Exact drill-down carries both task and
job identity. Harbor retains numeric metric and pass@k authority; GE projects
state and comparison-safe evidence rather than inventing scores.

Delivery submission has a separate eligibility service over validity-gate
history and credential provenance. Permission to run a task is not proof that
its evidence is eligible for a delivery target.

## Launch-gate freshness rule (ticket 169)

`web/src/components/run-setup.tsx` gates a chosen target through
`targetIsCurrent` and `runTargetRefusal`, which `benchmark-run-launcher.tsx`
calls before submission. The rule: refuse a pick only on an explicitly
unavailable match in the provider's snapshot, or when the whole embedded
catalog is stale and the pick itself was never proven fresh. A model's mere
absence from the embedded snapshot is not staleness and is not grounds for
refusal, because the OpenRouter roster is now a bounded page, not the full
catalog — a pick can be real and simply outside the page that was embedded.
A pick carrying its own live-fresh source freshness (`modelFreshness`,
populated by the combobox search in `openrouter-model-combobox.tsx`)
overrides a stale embedded snapshot: the pick's own proof outranks the
snapshot it was found outside of.

Page-absence is not permanent leniency, though: `useDelistedTargetConfirmation`
confirms an absent-but-selected pick with one exact live lookup per id per
roster refresh, deduped, and never blocking on a failed lookup. Once that
lookup comes back with no match, the pick is refused with `"no longer
offered"` instead of staying silently current until the provider itself
rejects it at execution time.

## Native credential choice at launch (PR 346)

`benchmark-run-launcher.tsx` hands `AgentSelector` the vault credentials the
judge picker already fetches; the agent's route select lists every usable one
matching the roster's provider and kinds, and the pick's `credential_id` and
source ride the launch request unchanged. Without a list the select shows the
server-preferred credential alone, as before.

## Agent reasoning effort (2026-09-14)

A run may carry one reasoning effort for its single native agent. The provider
registry row is the whole rule: `effort_agent_kwarg` names the Harbor
`agents[].kwargs` key (codex → `reasoning_effort`), `effort_values` is the
closed vocabulary, and the live catalog model's `efforts` narrows it per slug.
`JobSubmitRequest.model_effort` and `RunGroupLaunchRequest.model_effort` are
refused with a target matrix or more than one agent, for a harness whose row
names no kwarg, for a level outside the vocabulary, and for a tier the picked
model does not list. The accepted effort is written into
`harbor_job_config.agents[].kwargs`, Harbor's own shape, so every lane runs it
unchanged; the runner compares an admitted model route on `name`/`model_name`
only and admits only flat scalar kwargs. Since launch-options layer 3 the web
sends the effort as `agent_options.reasoning_effort` through the generic
control described below; `model_effort` remains an API alias for one release.

## Launch options (2026-09-14, layer 2)

`agent_options: {kwarg: value}` on `JobSubmitRequest` and
`RunGroupLaunchRequest` is the generic form of the effort field above. The
service admits it with `admit_launch_options` from
`ge_core.harbor.launch_options`: the option must be declared by the pinned
agent, allowed by the policy table, fit its kind (enum choice, int, bool; JSON
strings coerce by the one `spelled_scalar` rule: unpadded `true`/`false`,
`-?[0-9]+`), sit inside the policy's `int_range` (`0..10_000_000`, so a
`max_turns` cannot stretch a run without bound), and, when bound to the catalog (`efforts`), be offered by
every picked catalog model (a present model with no tiers offers none). The
options ride one agent with at most one model, or exactly one exact target
(an OpenRouter-routed harness such as junie submits that way; PR 388's
browser walkthrough found the gap), never a gateway route: 422 from the
schema, 409 from the service. An exact target carries no catalog row into
admission, so a catalog-bound option (codex `reasoning_effort`) is refused
there rather than admitted against the vocabulary; a Harbor import or
descriptor failure while admitting options is a 409, never a 500. Admission
enumerates with `enumeration_credential`'s pick; when that pick is a sibling key
the provider rejected (`rejected_elsewhere`), it re-enumerates with the
launching credential itself (PR 391 r3). `model_effort` stays for one release as an alias for
`agent_options[<the row's effort kwarg>]`; the two disagreeing is refused.
Admitted values are written to `harbor_job_config.agents[].kwargs`, so they
enter the run-group cohort fingerprint. Both request digests hash one
canonical intent (`_canonical_run_intent`): the single harness comes from
`agents` or the sole exact target, option values are normalised by the same
`spelled_scalar` rule admission uses (`"12"` and `12`, `"false"` and `false`
hash alike; `" false "` and `"--5"` stay strings, never raise; independent of
which Harbor agents are importable), a generic effort option folds back into the
PR 384 `model_effort` digest key, and empty `agent_options` / absent
`model_effort` stay absent, so a replay in either syntax returns the original
group and pre-existing groups still match. `sandbox.disk_gb` (ticket 415)
sizes the gcpbatch boot disk per launch on jobs and run groups; the lane
registry row (`sizes_boot_disk`) says which lanes accept it, the value is
stored as `sandbox_disk_gib`, retries and regrades copy it, the comparison
fingerprint names it only when set, and a null is dropped from the request
digest, so historical groups and replays are unchanged.

Layer 3 (web): `LaunchOptionControls` renders one control per roster
`launch_options` row for a target (`RunTargetSelection.options`): enum and
bool as a select with the default first (`model default (x)` for a
catalog-bound row, taken from the picked model's `efforts`/`default_effort`),
int as a number input, str as text. Controls are hidden on a gateway route and
a catalog-bound control until the picked model lists a vocabulary (a
live-search pick beyond the embedded page keeps its tiers on the option, so
the bound control still renders). A rebuilt target carries its options across
credential changes in both the launcher and the workbench (`carryLaunchOptions`,
`carryOptionsIntoPick`); a model change resets only catalog-bound options. `launchOptionRefusal`
mirrors the server before launch: undeclared name, gateway route, declared
enum choice, whole-number int, boolean bool, and a bound value the picked
model does not offer. The same component sits in `AgentSelector` and the task
workbench's `EmptyRun`; the request carries `agentOptions` -> `agent_options`
on jobs and run groups, on the single-agent form and on a single exact target
alike (an OpenRouter-routed harness submits as one exact target; a
multi-target order with options is refused before launch). No
harness-specific code remains in the web launcher.

## Retry-policy registry (ticket 182)

`ge_core.retry_policy.RETRY_POLICY_REGISTRY` is the single declarative table
naming which `failure_reason`s are retryable, at which stage, and whether
retry is automatic; both `run_group_retries.py` and the worker's
terminalization derive their behavior from this one row set (principal
intuition 9 -- no parallel copy). `capacity_unavailable` is registered for
the agent and grader stages; the earlier five reasons remain agent-only.
`task_image_build_setup_failed` is also registered for agent and grader stages,
using the existing `SANDBOX_STARTUP_LOSS` classification. Builder creation and
bootstrap failures enter the same bounded retry path; contributor recipe failures
do not become retryable. This adds no credential substitution or budget authority.

- **Terminalization narrows, never widens.** A runner reports
  `failure_retryable`; the worker's `_record_terminal_failure` ANDs that
  with the registry's decision for `(failure_reason, failure_stage)`, so an
  unregistered reason stays non-retryable even if a runner claims otherwise,
  and a registered reason a runner explicitly narrows to `False` stays
  non-retryable.
- **A grader-stage retry regrades, not re-runs.** When the current failed
  slot's stage is `grader` and it carries a `retained_output_ref` (a durable
  CAS digest of the agent phase's output), `create_run_group_attempt_replacement`
  builds an agent-less replacement (`source_jobs` pointing at that digest)
  instead of cloning the agent config. The GCP Batch adapter's `submit()`
  detects the marker and starts the replacement handle already in the
  grader phase.
- **Any retained trial is regradable** (`POST /trials/{trial_id}/retry-grading`,
  principal 2026-09-15). The only gates are evidence and concurrency: the trial
  must carry an `agent_result`, its source must be an ordinary Harbor run whose
  evidence is still reachable, the task digest must still match, and no
  replacement may be queued or running (`grading_replacement_is_active`; a
  finished one, however it ended, is history). What went wrong last time is
  reported on the trial's `attempt_failure`, not used as a gate. The request
  may name a `judge_credential_id` and reviewed `env` selectors; selectors go
  through the same `build_job_env` rule a submission uses; a request that
  names `REWARDKIT_JUDGE` is the whole judge selection and replaces the
  source's judge rows (so a picked default model clears a refused pinned one),
  a CLI judge is refused a credential from another provider by its registry
  row, a credential-required judge with no credential is refused before
  enqueue. A judge the request leaves unchanged keeps the source's cloned gateway
  route; a switched judge gets a route rebuilt for it (ticket 445, below). Lane
  follows the source: a worker-local
  source (docker or gke) symlinks the retained trial tree
  (`prepare_grading_retry`); when that folder is gone but the source shipped it
  (`LOCAL_SHIP_PHASE`, 457), `prepare_grading_retry` rebuilds the one trial from
  the bucket instead (`_shipped_trial_dir`, `trial_subtree`) and rehashes it
  under the same evidence check; a Batch source builds the same agent-less `cas:`
  `source_jobs` config the run-group grader retry builds and keeps the
  source's sandbox placement; a lane the registry does not list, or lists
  without `grader_only_regrade`, is refused with a reason rather than an
  error. `grading_judge_switchable` is kept on the trial detail for a web build
  one release behind and is always true since ticket 445. Regrading a
  replacement trial regrades the attempt at its lineage root
  (`regrade_root_trial`), so every regrade of one attempt shares one
  `retry_of_trial_id` and only the newest successful one is authoritative. A
  worker-local tree is digested with a stat-first byte bound
  (`REGRADE_EVIDENCE_MAX_BYTES`) and a streamed hash, never a whole-file read.
  Harbor's cas regrade reprocesses every trial in the retained tree, so a
  remote source is accepted only when it is single-slot (one agent, one
  attempt); a multi-trial remote source is refused with that reason.
- **Operator "retry retryable failures"** (`POST /run-groups/{id}/retry`
  with `reason_codes` omitted) auto-selects every reason an operator may rerun
  that the group's failed current slots carry: the registry-retryable ones, and
  `platform_failure` (ticket 445, below).

## Operator retry, result recovery and judge switch (ticket 445, 2026-09-18)

Principal rulings: "everything should be retryable and with a different judge if
need be", and "this all needs to be in the database or the bucket". Six gcpbatch
runs had succeeded on the VM, failed result processing, and read "not retryable".

- **The automatic scheduler keeps the registry; the operator does not.**
  `SystemErrorKind.PLATFORM_FAILURE` is retry-eligible but is in no registry row, so
  `schedule_automatic_run_group_retries` never selects it and nothing relaunches
  spend on its own. `_operator_retry_classification` returns the registry kind for a
  retained retryable failure and `platform_failure` for any other failed,
  uncancelled current slot, including one with no `failure_stage`,
  `failure_reason` or `failure_retryable` at all. A registry reason waits only
  until the automatic scheduler has recorded a decision, whatever it decided
  (`_operator_retry_eligible_clause`; before 445 only count or spend exhaustion and
  a credential refusal opened it); a platform failure does not wait
  (`_operator_selectable_clause`). A refusal that would repeat is refused again on
  the operator's attempt and counted as skipped. A double press is one
  replacement: the operator request's idempotency key is unchanged.
- **A retry says what it skipped, and the retry-state prices it** (ticket 458, run group
  `8f46380b`, 2026-09-21: 50 slots at $1.50 were retried twice with the runs table's default
  ceiling of `0`, every replacement was refused for spend, and the API answered 202 with
  `created_count=0` and no reason). `retry_run_group_failures` now counts each skipped slot
  under its refusal: a `RunGroupRetryExhausted` by its `RetryScheduleReason` value
  (`spend_ceiling_exceeded`), the two pre-checks as `retained_trials` and `replacement_limit`,
  a credential refusal as `credential_unavailable`, any other as the one code `refused` with
  its text in the API log (the text can name an image or an endpoint). The response carries
  that as `skipped_reasons`; an idempotent replay returns it empty, since the reasons are not
  stored. `retry-state` adds `retryable_estimated_usd`, the ceiling a full retry needs. It
  counts the retryable current slots per source job in SQL and leaves out a source that holds
  a `Trial`, since the retry skips that source (`retained_trials`). Each slot is priced as a
  replacement stores it, `_estimated_slot_spend` through `float`, the sum is rounded up to
  the 8 places `spend_ceiling_usd` accepts, and it is serialised as fixed point, never with an
  exponent. It covers every retryable slot, also past one request's replacement limit. The
  runs table starts
  its limit at that estimate rounded up to cents on the decimal string, never through a
  float, sends the limit the box shows (a kept idempotency intent is dropped when the limit
  changed), shows the estimate beside the button, and
  reports a retry that created nothing as an alert with the reasons in words.
- **A model's own failure is retryable too** (principal, 2026-09-18: "models are non
  deterministic one fail today might be one that passes in 5 mins"). `agent_execution`
  and `model_execution` are operator-selectable as `platform_failure` like any other
  unregistered reason; the automatic scheduler still never retries them
  (`test_automatic_retry_ignores_model_execution_failure`). The replacement is an
  ordinary lineage replacement, so the original attempt stays in the slot's history.
  `unavailable_count` now counts only failed runs whose cancel was requested.
- **Exhausted result processing names itself.** `_finalize_terminalization_failure`
  stamps `terminal_result_processing_failed` (stage from `_retry_failure_stage`,
  `failure_retryable` false) when nothing classified the job, so a failed run never
  reads "classification pending" for ever.
- **A rerun is held to the account ceiling.** The retry route puts the summed estimate
  of the replacements it just created, per submitter, to `enforce_ceiling` (the same
  meter call a first submit makes) inside one savepoint, so a refusal answers 402 and
  leaves no replacement behind (`replacement_estimates`,
  `test_an_operator_rerun_is_held_to_the_account_ceiling`; Codex security, PR 441). The
  caller's `spend_ceiling_usd` stays a second, caller-chosen bound, not the account's.
- **Result recovery is the free rung.** `POST /run-groups/{id}/recover-results`
  (`recover_run_group_results`) selects current slots that are `FAILED` with
  `terminal_status` `SUCCEEDED`, not cancelled, and no `jobs` row, and resets each to
  what `store.claim_terminalization` scans for: `RUNNING`, the terminal status kept,
  `terminalization_attempts` zero, no lease, no failure fields. The worker's
  terminalization lane collects and ingests it; no job is created and no VM runs, so
  a second press finds nothing. `retry-state` reports `recoverable_count`.
  `GcpBatchRunner.collect` re-extracts the phase archive when the local result is
  missing, as `AwsBatchRunner.collect` already did, so the lane heals itself too.
- **A regrade may switch to any judge.** When `REWARDKIT_JUDGE` differs from the
  source's, `_regrade_judge_route` replaces the clone. A gateway-routed judge
  (self-hosted, CheaperInference) gets a judge-only `job_gateway_routes` row: `model`
  and `judge_model` both the judge alias, its own key, validated by
  `_gateway_judge_intent` exactly as a fresh submit validates it, funded `platform`,
  capped by the submitter's own per-run limit like a fresh submit (461); one judge trial
  (`estimate_task_job_usd`) still raises the spend-ceiling estimate for a platform-billed judge. The worker sends no
  `extra_models` when the two aliases are equal. A credentialed judge gets no route,
  so an agent's self-hosted model need not be loaded to grade, and a gateway judge
  drops the source's judge credential. No gateway, an unserved or uncertified alias,
  or a BYOK-funded source is refused; no path accepts a switch it cannot serve.

## Admin run purge (ticket 455)

Principal: "we should ... give admins the authority and a button in settings to
delete failed runs." Completed runs are never touched (ticket 453). A purge removes
a failed or cancelled run's files and keeps its rows, stamped `purged_at`
(principal's decision O1, 2026-09-21).

- **Why the rows stay.** Measured on the application database (2026-09-21): of 195
  eligible jobs, 180 carry a `run_group_attempt_executions` row (`ON DELETE
  RESTRICT`), 76 a `job_gateway_routes` row, and 10 carry `cost_attribution`
  rows, which cascade off `trials`. A row delete would fail for most jobs after
  their files were already gone, and would erase spend for the rest. Ten foreign
  keys restrict a delete of these tables. Stamping walks none of them.
- **Two routes, admin-gated** (`deps.Admin`): `POST /admin/runs/purge/preview`
  (`preview_purge`) reads only, and `POST /admin/runs/purge` (`execute_purge`)
  acts on exactly the jobs a live preview showed: at most `_PREVIEW_JOB_IDS_SHOWN`
  (200) a purge, with `total` saying how many more are eligible. A purge without a
  matching, unexpired token is refused with 409 `purge_preview_expired`, and a token
  is good once (`_consume_preview`, a one-shot cache in the API process). The preview
  also returns `counts`, every eligible run by lane and status (`eligible_counts`, the
  same query grouped), so it covers the whole set and not only the ids one purge acts on.
- **Settings, "Failed runs"** (`web/src/app/(app)/settings/failed-runs.tsx`, admin
  only, a row in `settings-sections.ts`). The filter is status, lane and age; the lane
  options are read off an all-lanes preview's `counts`, so a new lane needs no web
  edit. Nothing is removed by a preview. A purge needs a preview on screen and a second
  confirm that names the number of runs; changing the filter drops the preview, and the
  token is dropped after every purge attempt. The filter is locked while a purge is
  running, so its progress stays on screen. The result lists each run that was not
  purged with its step and reason, and the cached runs lists are invalidated.
- **Never eligible is a property of one query** (`eligible_jobs_query`): the job
  is a `harbor_run` (gate and trial-analysis jobs share the table and are never
  purged), `PURGEABLE_STATUSES` (`failed`, `cancelled`) is intersected with the
  caller's statuses, `finished_at` must be at least `MIN_PURGE_AGE` (24h) old,
  `purged_at` must be null, a job with any `trial_rewards` or
  `trial_criterion_results` row is out, since a failed job can hold graded trials,
  and so is a job one of whose trials a pending or running regrade points at
  (`retry_of_trial_id`), because `prepare_grading_retry` reads that trial folder in
  place. `_purge_one_job` first takes `FOR UPDATE` on the job row, the lock
  `ingest_job_result` takes, holds it to that job's commit, and only then runs the
  same query for the one job (`_still_eligible`). Not closed: ingestion does not
  refuse a job that is already purged.
- **One commit a job** (`execute_purge`). The audit row commits first, then each
  job's stamp and outcome row commit together. A job's files cannot come back, so a
  failure on a later job must not roll back an earlier stamp; a job that raises is
  rolled back alone and recorded with its reason. A commit that fails after a job's
  files went is inside that boundary (`_record_outcome`): the job is recorded as not
  purged at step `database` with the counts of what went, the next job goes on, and
  the unstamped job is still eligible, so a later purge stamps it. The header's totals
  are added to in each job's own commit; there is no totals step after the loop to fail.
- **Bucket, then local folder, then the stamp; a job stops at its first failed
  step** (`_purge_one_job`). Objects already deleted when the bucket step fails are
  still counted (`_BucketStepFailed`), as are bytes removed before the local step
  fails (`_LocalStepFailed`), and a store whose `close()` fails is logged,
  not failed (`_close_store`). The bucket step deletes the named
  `jobs/<job_id>/...` objects (remote lanes only). Nothing under `sha256/` goes
  here (459): a leaf blob may be shared with a kept run, and the tree's root
  manifest is the sweep's only trace to those leaves, so
  `ge-ingest content-store-sweep` reclaims both once nothing reaches them. The local
  step acts only on a folder inside `Settings.runner_work_dir` that has the shape
  a runner writes: a batch job dir (`batch_job_dir`) or a local lane's run folder
  (`run_outputs.local_run_folder`), and that is named for this job's id
  (`_local_target`), since `batch_job_dir` checks a folder's shape and not whose
  it is.
- **A purged run is hidden, not gone from the database; its tree is meant to be
  gone from the routes that serve it.** `GET /runs` leaves out `purged_at` rows
  unless `include_purged=true`, and `RunRead.purged_at` tells them apart. Run
  groups still count the job, so a group's attempt history and totals do not
  change. `run_outputs.phase_output_digests` returns nothing for a job whose
  `purged_at` is set (459) -- the one rule both `job_output_reference` (trial
  files, artifacts) and `job_logs.read_job_logs` (retained logs) resolve through,
  so none of the three routes reads a purged job's tree even though the bucket
  copy the local step could not reach (a local-ship lane's shipped tree, a shared
  leaf blob) may still physically exist until the sweep runs.
- **`ge-ingest content-store-sweep`** (459, `content_store_sweep.py`) reclaims
  a purged run's content-store tree, which the purge step leaves in place, in every
  store a tree can land in (`configured_content_stores`: the CAS bucket, the gcpbatch
  bucket, each awsbatch region's bucket per phase): it walks
  `default_storage.iter_digests()` against every digest the schema's own
  `digest_check` columns declare as a possible CAS reference (read off
  `Base.metadata`, so a new digest column needs no edit here), plus
  `job_provider_phases.output_digest` and the two `cas:<digest>:<job_id>`-wrapped
  columns (`retained_output_ref`, `source_evidence_digest`, 182) that predate that
  constraint, plus a CLI import's `output_dir` path digest and its projection
  snapshot digests inside `harbor_job_config` -- a job-scoped digest is excluded from the live set for every job
  whose `purged_at` is set (a subquery, never an expanded id list). A still-live
  root's manifest is decoded to protect its leaves too, only when it is under
  `MAX_MANIFEST_BYTES`; a purged job's roots come from its phase rows or, for a
  job that failed before ingest, the runner handle it kept, and every unpurged
  job's handle digests are in the live set too (471: `run_outputs` serves the
  tree a handle names even when no phase row was ever written). Dry run by default; `--delete` removes only a digest this pass can
  trace to a purged job's own manifest (that job's `output_digest`, decoded now):
  leaves during the walk, the root manifests last and only when no `--limit` cut
  the walk short, since a root deleted before its leaves would leave them
  untraceable; anything else unreferenced is reported (counts, plus a bounded
  sample), never deleted by this command. `--delete` is refused while any run is
  not terminal, since a live run's publisher skips an upload whose digest already
  exists and would then reference a blob the sweep just removed. The storage port gained `stat` and
  `delete`, one object by digest, no prefix delete, implemented on all three
  adapters.
- **Every purge writes an audit row** (`run_purges`, `run_purge_job_outcomes`;
  migration `455f6a7b8c9d`, which also adds `job_submissions.purged_at`): who,
  when, the filter, the job id set, and one outcome row per job. Normalized, not
  jsonb, per `test_category_b_tables_have_no_jsonb`.

## Related contracts and evidence

- [Outcome classification](run-outcome-classification.md) owns ingest decisions.
- [Worker operations](../runbooks/worker-loop.md) owns leases and recovery.
- [Credential vaulting](oidc-byok-vaulting.md) and [gateway routing](platform-gateway.md)
  own role selection and runtime model access.

This page was reconciled against services and their frontend consumers. It does
not certify a fresh benchmark run or claim completion of canary/quota admission
work retained in private Ticket 174.


## AWS physical execution admission

The optional [AWS Batch lane](aws-batch.md) freezes CPU, memory, disk and regional
image aliases at submission. It materializes the stored task before admitting
resources and refuses unsupported host classes or image mappings. Execution lanes
come from one registry (`ge_api.services.run_group_lanes.EXECUTION_LANES`): the
readiness endpoint lists every lane with its live readiness, the CLI `--sandbox`
choices and the launcher radios derive from that list, and a sandbox provider
outside the registry is refused at validation (PR 248).

AWS groups create one physical job per task/target/sample, while task-level
children retain their existing summary role. Each physical Harbor config has one
target and one attempt. Queries choose a representative task job instead of
multiplying result rows through all physical memberships. Existing Docker/GCP
fan-out and historical idempotency hashes retain their behavior.

`run.parallelism` is optional and positive. An omitted value admits the initial
group together, with one durable acquisition deadline across worker ticks.
A deliberate limit admits waves; retries and new waves get fresh acquisition
windows. A single-task AWS submission must describe exactly one execution;
multiple targets/samples use the group endpoint.

AWS capacity and startup refusals are typed retryable system failures through
the shared retry-policy registry (`capacity_unavailable`,
`grader_capacity_unavailable`, `startup_timeout`), bounded by the group's frozen
automatic-retry budget like every other provider; a zero budget leaves them to the
operator. An operator retry retains logical lineage and frozen resources in a new
physical job.

## Studio lane admission (ticket 415, layer 3 of 3, 2026-09-16)

A self-hosted endpoint of `ServerKind.UNSLOTH_STUDIO` or `ServerKind.LLAMACPP`
carries a probed lane ceiling (`endpoint_models.parallel_slots`, valid only
while `loaded` is true). `ge_worker/studio_admission.py` reads every PENDING
job's self-hosted aliases off `job_gateway_routes` (`model`, `judge_model`),
sums the `n_concurrent_trials` already reserved on RUNNING jobs touching the
same endpoint(s), and admits oldest-first up to what remains -- the rest stay
PENDING. `store.claim` gained `exclude_job_ids` for this, wired into the
local/remote claim loop and, via a post-filter on `_aws_claimable_ids`, the
AWS ranked admission above. An admitted job's `n_concurrent_trials` is
stamped onto its `harbor_job_config` at claim time, capped at
`min(requested, trial_count, remaining lanes,
RunnerSettings.n_concurrent_trials)` -- never raised above a caller's own
lower concurrency. Submission never refuses for capacity; it refuses only
when a lane-bearing endpoint has nothing loaded yet.

**PR 410 review round 1** (seven Codex findings, all fixed with a named
red-then-green test): a live `/v1/status` refresh runs before judging
candidates on any endpoint with a pending lane-bearing candidate, throttled
to once per endpoint per `STUDIO_LANE_REFRESH_SECONDS` (30s) and
best-effort, so a model unloaded from Studio's own UI is not admitted on
stale stored facts. A RUNNING job with no `n_concurrent_trials` stamp (a
legacy row) is charged `min(trial_count, ceiling)`, not zero. A RUNNING row
holding no execution slot -- `terminal_status` set, or a GCP Batch
quota-wait with no Batch job yet -- is excluded from used lanes. The
admission candidate query and `store.claim` share one readiness predicate
(`ge_worker/store.py` `claim_readiness_conditions`), so a job still waiting
on its image build is invisible to admission and cannot block a ready
sibling. `n_concurrent_trials` is excluded from the duplicate-submission
intent compare (`_fanout_config` in `ge_api/services/jobs.py`) and stripped
by every retry/clone site in `jobs.py` and `run_group_retries.py`
(`ge_core/harbor/lane_reservation.py` `strip_lane_reservation`), so the
worker's own claim-time stamp cannot make an identical retry read as
changed intent (409) or hand its reduced concurrency down to a new
physical job.

## AWS central image references (232)

AWS submission resolves image aliases from ingest-produced registry-digest rows
and freezes their Artifact Registry references in existing job image records.
It accepts embedded central digests and refuses foreign or unresolved images;
no regional mirror map participates. Resource sizing still uses recorded image
bytes. The worker preserves these references through agent and grader phases.


## Per-task source builds (GE-265)

Individual and grouped GCP/AWS submissions inspect explicitly opted-in source
bundles and exclude source output aliases from registry requirements. For these
tasks, the immutable bundle takes precedence over stale flattened image indexes.
Image-only Compose services use the same immutable task approvals. Shared-image
inventories retain their catalog mapping behavior. Provider enablement, resource admission,
and credential requirements continue to gate launch.

## AWS image and network admission (232 follow-up)

AWS submissions size disks from the same accepted task version's image bindings
used to freeze registry digests. A later catalog publication under an existing
alias cannot reduce the reservation for the admitted older image. Admission
refuses an estate whose disk class cannot fit that reservation before capacity
allocation. Unknown recorded sizes remain best-effort zero.

AWS resource inspection also rejects task-authored Compose networking that can
escape the managed bridges: `network_mode`, custom/external network definitions,
nondefault attachment options, includes and extensions. The direct Harbor runtime
rechecks these controls before startup, including extra Compose overlays.
Frozen task selection, durable leases, retry lineage and gateway-route persistence
retain their existing contracts.

## Immutable source dependencies (GE-265B)

Both providers require an accepted source task and its exact stored approvals.
Missing, foreign, mutable, or unavailable digests produce named admission
refusals; source dependency failures never trigger per-task image publishing.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.


## Isolated source-build networking (GE-265A)

On-demand admission now requires metadata.ge.build_network and a pinned trusted egress helper independently of runtime networking. Runtime phases validate policy again before staging, reject mixed source/shared manifests, and stage only trusted bootstrap images. Task-controlled dependency pulls run inside the build boundary.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or AWS/local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. AWS and local authentication behavior remains unchanged.


Exact digest-pinned ancillary images are sized without mutable task bindings.
Exact-reference inspection evidence is retained across registry-copy RepoDigest
differences; repository/alias fallback requires matching the pulled digest.
Duplicate content sizes use the maximum once, and unrelated mutable aliases remain
restricted to the accepted task's bindings.


## Automatic runner image recovery (2026-09-10)

A schema-incompatible GCP image now reports repairable image drift at readiness,
so admission queues the run behind a rebuild instead of reporting ready and
failing at worker launch. `rebuild_required` is a server-owned readiness field;
only image incompatibility may defer admission, while unrelated refusals remain.
The launcher polls readiness, shows the selected lane's preparation message,
permits queued submission, and retains the rebuild notice.

The background worker also detects incompatibility without a launch. Builds,
failure propagation and the claim gate are provider-scoped: a GCP build cannot
release AWS work. Before dispatch, the worker adopts the latest successful
immutable reference for the selected provider and contract. See [worker recovery](../runbooks/worker-loop.md#automatic-runner-image-recovery-2026-09-10)
for Beast execution, verification, bounded retries, migration and evidence limits.

## Retained job logs (2026-09-10)

`GET /jobs/{job_id}/logs` exposes each retained phase's Harbor diagnostics to the
submitter or an admin, using the same non-disclosing 404 as job status. It does
not require a Trial row. GCP and AWS reads use the phase output manifest and
configured cloud estate (`phase_storage`, and `phase_output_digests`: the ingested
`job_provider_phases` row, else the runner handle in `external_ref`; the trial
artifact locator of ticket 445 uses the same two); the local lane reads the fixed runner log path and
immediate trial directories while this host holds them. A finished docker job's folder is shipped and, once
that upload is verified and its row committed, removed (457, `_ship_local_output`); on a
host that does not hold it, `read_job_logs` finds the local log missing and reads the same files from the shipped tree's
manifest through `retained_log`, the reader the batch lanes use
(`test_a_shipped_docker_job_serves_its_log_from_the_bucket`,
`test_log_route_serves_a_shipped_docker_job_once_the_folder_is_gone` through the route). The allowlist includes `harbor.log`, `job.log`,
`trial.log`, and `exception.txt`, so environment-setup tracebacks remain visible
even when stdout contains only Harbor's summary. File headers identify each source;
configuration files are excluded. Sources share the 32 MiB budget and a 128-file cap.
Local files must be regular files before and after opening. Nonblocking,
no-follow opens reject FIFOs and replacement races without holding reader slots
indefinitely. No caller may select arbitrary paths, buckets or content digests.

Reads are bounded to a 16 MiB manifest and 32 MiB source log. The complete
bounded log is verified and scrubbed against submitter credential values as well
as recognized token patterns before returning its final 256 KiB, so
truncation cannot expose credentials spanning the preview boundary and late
errors remain visible. Larger sources return an explicit `too_large` state. Excess companion-file counts
fall back to the root log when present, or a capped companion set otherwise,
with the preview marked truncated.
Before runner submission, the worker commits an append-only redaction context
containing the exact injected agent, judge and gateway masking inputs. SecretStore
holds the values; `job_log_redaction_contexts` contains only opaque references.
Readers union all attempts, extracting sensitive JSON leaves as well as masking
recognizable token formats. Original credential rotation or gateway-key deletion
therefore does not remove those masking inputs. Explicit credential revocation
immediately invalidates associated contexts, including inherited regrade copies.
User erasure nulls credential associations instead of blocking deletion. A worker
pass deletes at most 32 invalidated copies, recording attempts and completion;
failed deletes rotate behind unattempted work. Physical cleanup is asynchronous,
while reads immediately refuse incomplete masking. Missing or corrupt recorded
contexts refuse access before cache reuse. Job deletion releases the references
for the existing serialized secret garbage collector. A capture exceeding the
1 MiB diagnostic limit persists an explicit unavailable marker instead of failing
an otherwise valid execution. Readers cap captures at 128 and aggregate context
at 16 MiB; uncertified diagnostic states propagate through retries and regrades.
Missing/corrupt secret material still refuses capture. These limits never permit
partial masking against only an older subset of inputs. Incremental length checks
bound the unique input set before JSON serialization; the final encoded-size check
still enforces the exact stored-byte limit.

The first claim commits an empty (or inherited regrade) baseline before prelaunch
preparation. A transient gateway failure can then retry and record the first real
execution's inputs, while historical attempts without a baseline remain unknown.
A retry cannot establish coverage for old appended logs that lack a context.
Regrades inherit their source job's inputs. Automatic grader retries resolve their
FK-backed predecessor and verify owner, task, retained reference and CAS regrade
configuration. Unknown retry history or unverified lineage persists an explicit
uncertified marker; execution continues while previews refuse partial masking.
Untouched historical jobs retain the existing credential lookup policy;
subscription history without recorded inputs remains
withheld. Capturing injected inputs does not capture arbitrary credentials minted
inside a child process during execution: this is read-time masking, not a claim
that raw stored artifacts were sanitized at their source. Missing artifacts and
retrieval failures remain distinct states. OAuth batches complete their network calls under per-credential locks before
short registry publication, so a slow token endpoint does not hold the global
launch lock. The context tables require migration
`f641a0d27e9b` before deploying the new worker or reader.
Logs are streamed while execution runs (414 layer 3): the docker lane's growing
`harbor.log` from the worker's disk and, on the batch lanes, the
`harbor.log.tail` object the agent VM pushes to its bucket, which the API reads
there (`relayed_log_tail`, ticket 445; no worker copy), are returned with
`streaming: true`, scrubbed like every other read, and cut at the last newline
so a partially written credential cannot escape through a live snapshot; a
batch job whose tail has not arrived answers `agent: pending`. Cloud cleanup
failures affect only their own phase and do not discard other phase
diagnostics.

Per-process request admission bounds expensive reads globally and per principal.
A bounded cache retains sanitized remote previews by immutable output digest,
storage identity and credential fingerprint; credential availability is checked
before reuse. Mutable local logs are read afresh. Cancellation does not release
an admission slot while its background read or scrubbing work is still active.

GCP reads honor the configured worker credential through the shared factory
loader; AWS reads use the configured profile and phase-specific CAS prefix.
Completed agent/grader digests can be read from the current durable handle while
the job is still running, without waiting for terminal phase-table projection.
This is retained output, not live cloud stdout streaming. Reading logs neither
creates a trial nor changes job status.

## Provider-qualified platform intent — 2026-09-10

Explicit `gateway: "litellm"` submission canonicalizes an unqualified legacy
model to OpenRouter, while a registered prefix such as
`cheaperinference/gpt-4.1-nano` remains unchanged. For compatibility, any
unregistered qualified-looking value remains an unqualified legacy OpenRouter
model id; malformed ids and invalid registered-provider ids fail before a key
is minted. The browser uses the same qualified roster id
when deciding whether a selection needs the gateway, so it cannot silently
reinterpret a CheaperInference choice as OpenRouter.
The run-setup credential selector delegates that comparison to the shared
`gatewayModelId` helper, keeping the retained smoke fallback consistent with
the provider-qualified choices returned by the roster.

## User-funded CheaperInference intent — 2026-09-11

The roster may expose two choices for the same `cheaperinference/<model>`: the
operator-funded Platform route and a `byo_api_key` route keyed by the caller's
CheaperInference credential UUID. The browser preserves the funding route,
`gateway: "litellm"`, and credential UUID together. Admission rejects mixed
funding routes, credentials, providers, or canonical models within one physical
job.

BYOK admission requires a fresh credential-scoped catalog price and retained
LiteLLM proof for every selected harness. It persists an opaque per-job alias but
never the upstream key. Input/output and available cache prices are frozen with
the route, and the spend ceiling uses the sum of input and output token rates.
The worker creates the transient LiteLLM deployment and
virtual key immediately before launch. Harbor sees neither the CheaperInference
key nor a provider-specific environment variable; retained job aggregates and
trials replace the opaque alias with the canonical model identity before replay
authentication and persistence.
If a queued job reaches activation after its retained price timestamp expires,
the worker refuses it before resolving the provider key or registering the route.

The server switch `GE_CHEAPERINFERENCE_BYOK_ENABLED` defaults false. Disabled
servers omit the BYOK route and refuse new credential custody, admission, and
activation while leaving active-route cancellation and cleanup operable. It is
enabled only after the LiteLLM GW-05 recovery gate passes.

## Provider-named route picks — 2026-09-16 (PR 412)

The workbench run-setup route and funding-route selects label the gateway route
by the provider the platform key funds (`platformRouteLabel`) and a user-funded
route by provider and credential (`byokRouteLabel`), both shared with the
launcher's agent selector. The submitted intent (`gateway: "litellm"`,
`credential_source`, `credential_id`) is unchanged; only the option text is.
