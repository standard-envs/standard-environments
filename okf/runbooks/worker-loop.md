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
timestamp: "2026-10-02T12:00:00Z"
status: stable
sources:
  - ".notes/runbooks/worker-loop.md"
  - ".notes/running/note.md"
  - ".notes/tickets/functional/done/182-infrastructure-failure-retry-policy.md"
  - resource: "packages/ge-core/src/ge_core/live_relay.py"
verified:
  by: "runner-stack-conflict-reconciliation"
  at: "2026-10-02T12:00:00Z"
  details: "PR 599 builder environment (2026-10-01): corrected the runner worker/queue and Docker/scratch descriptions against runner_main.py, main.py, runner_image_activities.py and RunnerPublicationSettings in config.py; actual template provider-stanza dotenv parsing confirms the valid disabled AWS default, and a temporary complete enabled estate reaches _authorize_build while disabled/foreign destinations and workflow identities refuse. No cloud jobs or deployment changes. Earlier: gRPC log noise (2026-09-30): the startup paragraph says ge_worker/__init__.py defaults GRPC_VERBOSITY to ERROR before any submodule imports grpc; re-read against __init__.py and ge_core/grpc_logging.py; test_the_package_sets_error_verbosity_before_grpc_loads red then green. Earlier: In-process Cloud SQL (2026-09-30): the startup paragraph says the control lease connects through connect_one, in-process when GE_API_CLOUD_SQL_INSTANCE is set; re-read against control_lease.py and worker main.py; test_the_lease_connects_in_process_when_env_names_a_cloud_sql_instance red then green. Earlier: Harness release sync (2026-09-30): the Schedules sentence adds harness-release-sync and GE_WORKER_HARNESS_RELEASE_SYNC_INTERVAL_SECONDS (0 disables), read against settings.py and schedules.py. Earlier: Self-hosted alias quant (2026-09-30): studio_admission.py _ALIAS_MATCH also matches a row's legacy_gateway_alias; re-read the admission paragraph (captured waiting set, Studio and run-group passes, ID filters) against studio_admission_for_tick, nothing this note documents changed. Attestation only. Earlier: Test-speed review (2026-09-30): the process_wheels paragraph says its wheel directory is removed at process exit and at once on a failed build; re-read against runner_code.process_wheels; test_a_failing_wheel_build_leaves_no_temp_directory and test_built_wheels_live_until_the_process_exits_then_go. Earlier: Temp leaks (2026-09-29): image_build.TaskImageBuilder with no state dir now registers weakref.finalize to remove its mkdtemp root and removes it when construction fails after mkdtemp; stateful roots keep the journal. Re-read against image_build.__init__/close/cleanup_image_builds; test_task_image_build's two leaves_no_temp_root tests red then green. Earlier: Secret GC schedule (2026-09-29): the startup paragraph names the new weekly secret-gc housekeeping row and its setting (settings.py secret_gc_interval_seconds, service.py JobService.collect_orphaned_secrets); re-read against schedules.py; worker test_schedules and test_durability green. Earlier: PR 551 review (2026-09-29): a local job's finish also sweeps, a throttled call schedules one sweep for the interval's end (_sweep_bundle_cache_later, cancelled in close), and evict_bundles renames aside and restores a directory touched after its scan; re-read against worker service.py and ge_core/bundle.py; test_a_finished_local_job_sweeps_the_bundle_cache, test_a_throttled_sweep_still_runs_once_the_interval_passes, test_a_bundle_reused_after_the_scan_is_put_back_not_deleted and test_a_hit_evicted_between_check_and_touch_is_rebuilt red then green. Earlier: Review round (2026-09-29): _bound_bundle_cache sweeps at most once per _BUNDLE_SWEEP_SECONDS (60 s) instead of on every local launch; test_a_burst_of_local_launches_sweeps_the_bundle_cache_once red (40 sweeps) then green. Earlier: No local task data (2026-09-29): post-publish remap reads admission_view; new bundle cache sweep after local preparation; runtime index sweep without bundle root; re-read against worker service.py _recheck_image_publish, _bound_bundle_cache and _index_task_runtime; worker test_job_submission.py green. Earlier: Zone stock-out placement (2026-09-28): run-group placement section rewritten for gcp_zone_stockouts marks (30-minute STOCKOUT_TTL_SECONDS, cleared on a hold), the ranking order, the compare-and-swap move in either direction, one pass per poll with the candidate-left report, the _INSERT_FAILURE_MARKS wait, the grader phase gate and the delete-timeout release; re-read against placement_observer.py _decide, store.py move_placement_decision/record_zone_stockout, service.py _group_eligible_from, placement.py group_eligible_candidates and gcp_batch_runner.py _place/_probe/_release; worker placement, replay and ge-core runner suites green. Earlier: PR 522 principal ruling (2026-09-28): the shared and control queue names carry the deployment; re-read against main.py and config.py. Earlier: Main VM layer 1 (2026-09-28): process_wheels reads a deployed image's wheels from GE_RUNNER__CODE_WHEELS_DIR (manifest digests checked) before any checkout; the control lease and deployment scope are described in temporal-orchestration.md; re-read against runner_code.py, control_lease.py, main.py, activities.py, service.py and store.py; worker test_control_lease, test_deployment_scope, test_instance_lock and ge-core test_runner_code green. Earlier: mTLS (2026-09-27): the cutover's worker start names GE_TEMPORAL__TLS_* from tls.sh client; live e2e on 2026-09-27 from this worktree over the tailnet (ge-temporal:7233) with per-process client certificates, a disposable copy of ge-dev-pg migrated to 0a0bcd627c72 and namespace ge-e2e (both deleted after): gcpbatch job SUCCEEDED with one agent and one grader Batch job; docker job SUCCEEDED on the host queue; a job cancelled before capacity and one cancelled with its agent VM RUNNING both ended CANCELLED (agent Batch job CANCELLED, no grader); SIGKILL of the worker while the agent was SCHEDULED, then restart, ended SUCCEEDED attempts=1 with one Batch pair; all eight housekeeping Schedules ran through the server's system worker. A second docker task failed on a missing local verifier base image (environment, not the change). Earlier: PR 503 review (2026-09-27): the rollback terminates only JobWorkflow, JobDispatcherWorkflow and HousekeepingWorkflow runs so dataset workflows on the shared server survive, and pauses the housekeeping Schedules by id; re-read against workflows/*.py and schedules.py. Earlier: Temporal job execution (2026-09-25): retitled; the implemented path, start-and-inspect, image-publish hold (now the PREPARE phase keyed by wait_reason), recovery bullets (heartbeat timeout, recover_launch, queue-keyed instance lock, fail-fast latch, cancel-not-terminate and the orphan reconciler) and a new cutover-and-rollback section with its SQL are rewritten against main.py, activities.py, phases.py, workflows/*.py, schedules.py, instance_lock.py, service.py and store.py; worker suite 849 passed on a fresh ge_test_temporal; cutover and rollback rehearsed live on a disposable ge-dev-pg copy. Earlier: Runner code per job (2026-09-23): the automatic runner image recovery section is replaced by 'Runner code ships per job': the toolchain-only image, RunnerCode shipping the worker's wheels to the lane CAS, the bootstrap's digest check, runner_code_unavailable, the Harbor/requirements/bootstrap contract refused at readiness and every launch, and removal of the rebuild queue (migration 63a252230ed3); the custom-agent binding and ticket-414 sentences now say the code ships per job; re-read against runner_code.py, runner_bootstrap.py, runner_contract.py, both batch runners, store.py and service.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): local_runner.py admits a harness version kwarg (_admit_harness_version) before launch-option admission; the worker loop itself is unchanged. Read against adapters/local_runner.py. Earlier: ticket 472 (2026-09-22): the held-job paragraph now says the 45-minute ceiling is applied after the poll and only to a publish still running or being restarted; a completed publish launches whenever the job is first claimed. Re-read against service.py `_recheck_image_publish`. Earlier: Ticket 457 part 3 (remove the local folder, 2026-09-22): once the `job_provider_phases` row is committed, `_remove_shipped_local_output` removes the folder off the event loop, guarded by a digest match against the durable row; a removal failure logs and the next terminalization pass retries. `ge-api docker-output-backfill --remove-shipped` (`remove_shipped_docker_run_outputs`) frees an already-shipped folder the same way, reporting bytes freed per job and in total, `--dry-run` removing nothing. Of the nine worker trust-pipeline suites the prior entry named as reading the folder after the ack, seven needed no change (their reads happen before the ack or never exercise the real removal path); `test_restart.py`'s single-output-directory assertion is replaced with a check that the folder is gone and exactly one `job_provider_phases` row recorded the ship, and `test_live_acceptance.py`'s post-terminal assertions move off local files onto `resolve_trial_stream` (see dataset-loading-pipeline.md). Re-read against service.py (`_ship_local_output`, `_remove_shipped_local_output`, `_discard_run_output`), docker_output_backfill.py (`remove_shipped_docker_run_outputs`) and cli.py (`docker-output-backfill --remove-shipped`); worker suite (843 passed), API test_jobs_api.py/test_job_logs.py/test_trial_artifacts_api.py/test_run_purge_api.py/test_docker_output_backfill.py (all passed), ruff and mypy clean. Earlier: Controller review of the 457 lane build (2026-09-22): the tree rebuilt from the bucket is removed with the wrapper at the terminal ack (it was left behind); re-read against ge_worker/service.py _discard_grading_retry_wrapper. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): when a local-lane trial's folder is gone but its `LOCAL_SHIP_PHASE` digest is recorded, `prepare_grading_retry` (jobs.py) now rebuilds that one trial from `default_storage` into `regrade-sources/<job>-shipped` (`materialise_dir` selected by the new `trial_subtree`, run_outputs.py), rehashes it with the same `bounded_tree_digest` the on-disk path already runs, and refuses the launch on drift from `source_evidence_digest`; a folder still present is read unchanged, and a source with neither folder nor digest gets the existing \"grading retry source outputs are unavailable\" refusal, not a new one; the worker's one call site gained `storage=self._services.storage`. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`), run_outputs.py (`trial_subtree`) and service.py `claim_and_launch`; API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: Ticket 450 (2026-09-22, controller): the live-publication paragraph now notes LiveRelayPush's boundary object for a retried VM that dies before its first step, pointing to the two-VM GCP Batch note for the mechanism; re-read against live_relay.py; ge-core live/relay suite green. Earlier: PR 453 review round 2 (2026-09-21): the held-publish paragraph now says a newer successful run of the workflow id is used before any restart, and that the stored cause is scrubbed and bounded; re-read against ge_worker/service.py (_recheck_image_publish, _newer_publish_succeeded, _restart_image_publish); worker job-submission suite 107 passed. Earlier: ticket 458 (2026-09-21): the held-publish step restarts a retryably failed publish and defers, instead of failing the job; paragraph added and re-read against ge_worker/service.py (_recheck_image_publish, _restart_image_publish); worker suite green. Earlier: PR 451 review round 1 (2026-09-21): gke ships too (one registry), leftover evidence/ blocks an upload, the run folder must be absolute and named for its job, local-lane reads borrow the application storage, the backfill limit counts work done and a commit failure stays inside one job; re-read against run_outputs.py, job_logs.py, docker_output_backfill.py and local_runner.holds_credential_material; API and worker suites 1206 passed. Earlier: ticket 457 controller rework (2026-09-21): the folder is no longer removed (a local regrade and nine trust suites read it), credential material blocks the upload, both cancellation acks ship, one writer serves the worker and the backfill; re-read against ge_worker/service.py (_discard_run_output, _ship_local_output, _finish_cancellation, _retry_cancellation_cleanup), run_outputs.py and docker_output_backfill.py; worker suite 833 passed. Earlier: ticket 457: the docker lane now ships its finished tree to `default_storage` with `put_dir_layered` and records one `job_provider_phases` row (phase=grader, provider=docker) once `exists(digest)` confirms the upload, before removing the local folder -- the same after-ack point batch discards its own scratch trees from; `lane_output_storage_for` (job_logs.py) gained a `LOCAL_SHIP_LANES` branch that opens `default_storage` directly for docker, never the batch handle `phase_storage` parses, and a `ge-api docker-output-backfill` command catches up an unshipped folder without deleting anything; rewrote the stale \"the docker lane's run folder is its record and is never touched\" sentence; re-read against service.py `_discard_run_output`/`_ship_local_output`, job_logs.py `lane_output_storage_for`, run_outputs.py `LOCAL_SHIP_LANES`/`job_output_reference`, and docker_output_backfill.py; worker durability suite green (161 passed), API test_job_logs.py, test_trial_artifacts_api.py and the new test_docker_output_backfill.py green, ruff and mypy clean; found and reported rather than fixed here: nine pre-existing worker trust-pipeline tests (test_restart.py, test_harbor_receipt_replay.py, test_harbor_preactivation_boundary.py, test_harbor_provider_liveness.py, test_harbor_reserved_fields.py, test_harbor_trust_activation.py, test_harbor_child_exit_recovery.py, test_live_acceptance.py, test_criterion_authority.py) read a docker job's local folder immediately after `service.poll()` reaches a terminal state and now fail once that folder is shipped and removed. Earlier: ticket 446: added what the live stream opens on (the task instruction as user step 1, the echo rule, the first-batch decision); re-read against live/publisher.py and live/watcher.py; ge-core live suites green, not a full-suite run. Earlier: ticket 445 D6: the scratch trees are now a slice attested against the shipped manifest; sentence added and re-read against batch_scratch.py. Earlier: ticket 445 second half: the live preview paragraph was rewritten: the worker does no preview work for REMOTE_PHASE_LANES, discards a batch job's phase trees after the terminal ack, and scripts/prune_batch_run_trees.py lists what older builds left; re-read against service.py _refresh_live_previews, _reconcile_terminal_previews and _discard_run_output. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 425 layer B: local_runner.py's OPENAI_COMPATIBLE verifier_env override, previously self-hosted-only, now also fires for a CheaperInference judge route (openai/cheaperinference/<slug>); merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: studio_admission_for_tick's tick now also owns Studio load orchestration for an unloaded/staged candidate -- one load per endpoint at a time (joined, not restarted), never evicting a model a running/admitted job on that endpoint uses, a 15-minute admission-level backstop beyond Studio's own load timeout, and store.fail_studio_load failing a still-PENDING job outright on a load failure or timeout420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: PR 418 r4 CodeRabbit (2026-09-17T02:55:00Z): the runner cancel settles an in-flight relay pull like a status does (test_a_cancel_waits_for_the_in_flight_relay_pull_before_asking_the_runner, red then green; worker durability suite green); live_relay.py declared as a source; then as before: PR 418 r4 (2026-09-17T02:20:00Z): one relay pull is budgeted across trials (MAX_TRIALS_PER_PULL in rotation, MAX_BATCHES_PER_PULL and MAX_PULL_BYTES shared, MAX_DISCOVERY_NAMES without an index) and a cut-off trial is served next lap; five red-then-green relay tests, ge-core, worker durability and API job-log suites green, repo-wide mypy clean; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: 414 layer 1 (PR 416): live modules moved to ge_core.live, one HarnessLiveProfile row per runnable harness, VM live publication through LiveRelayPush on the batch lanes; ge-core CI-style suite 2595 passed, worker test_durability and test_live_acceptance 151 passed (live-acceptance SSE timeout pre-existing on this host), ruff and mypy green; then as before: PR 398 r3: the local runner forwards DOCKER_DEFAULT_PLATFORM to Harbor so amd64-only images build on arm64 hosts (live smoke on a Mac; test red then green); then as before: launch options layer 1 rebased on main (#386): worker-loop unchanged by the stack; chained after the worker single-instance lock attestation; then as before: worker single-instance lock: per-kind flock at startup, tick re-loads rows after a poll rollback; services/worker/tests 874 passed (live-acceptance SSE timeout pre-existing on this host, fails on origin/main too), ruff and mypy green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: Re-attested after 233c-2b launch-path hook and admission gate; then as before: Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP token refresh: 46 focused tests and the real Docker hostile token-realm regression passed; no live cloud claim. Previous evidence: GE-265A: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. PR297 compatibility follow-through: 17 focused protocol and phase-transition tests passed; scoped source readiness regression tests passed. Prior merged evidence: PR297 compatibility follow-through: 17 focused protocol and phase-transition tests passed; scoped source readiness regression tests passed. Prior merged evidence: GE-265B: 101 focused core tests, 54 API admission tests, 30 runner/manifest tests passed; real Docker approved-base, inherited-ONBUILD denial and local-registry tag-repoint proofs passed. No cloud deployment or network-isolation acceptance claimed. Prior merged evidence: 233b: merged main after PR 287 (232a keyless Artifact Registry credentials); ensure_ready keeps the registry-credential step and checks every enabled region's runner image schema once per digest; then as before: 232 conflict resolution preserves GE-265 source builds and registry refresh behavior; pinned google-auth 2.57.0 constructs phase credentials with its default Google STS URL. Prior evidence: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming AWS journal migration a5b4c3d2e106 retained; GE-265 now follows it. Prior incoming evidence: PR 283 merged main after PR 284 (229d admission and web follow-on); journal schema, migration a5b4c3d2e106 and S3 rollback unchanged; then as before: 229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: PR 248 live rerun: the reconcile log line reports released hosts and failed allocations, and a sweep survives one failing allocation (packages/ge-core/tests/test_aws_batch_reconcile.py::test_one_failing_allocation_does_not_stop_the_sweep); services/worker/tests/test_aws_*.py 210 passed with test_durability and test_job_submission; then as before: PR 248 review round one: _launch_aws_jobs drops a group acquisition deadline that has already passed so later-claimed initial-group jobs get their own window (test_late_initial_group_jobs_get_a_fresh_acquisition_window); then as before: PR 239 follow-up (CodeRabbit outside-diff): claim_and_launch rechecks owner suspension right before runner.submit and refuses the unstarted job without charging an attempt (test_job_submission.py); then as before: PR 239: a suspended submitter is refused at claim without charging an attempt and fails its pending image-build spec; a suspension during compose cancels the build (test_image_build_jobs.py, test_job_submission.py); then as before: source-inspection; runtime not re-executed; re-attested for ticket 187 (PR 252), which added a submit-time runner-image schema preflight in gcp_batch_runner.py and registry.py and names the failing predicate in local_runner.read_handle; this page's subject matter is unchanged Incoming main evidence: Merged main 8265a1bd network/auth controls into the source review follow-up. Preserved immutable approvals, isolated BuildKit networking, scoped token renewal, and protocol fences; classified network/client initialization and later-recipe token failures as infrastructure and journaled network cleanup completion. Validation passed 541 focused source/runner/token/API tests and 2 group-retry regressions; 17 Docker/Harbor tests were deselected. Ruff and mypy passed. The prior controller gate at 89adadfb passed 6009 Python tests with 3 skipped. No new live Docker, cloud deployment, or production backfill is claimed. Opus review fixes (2026-09-28): _requeue re-lists positions when the settled candidate is missing from the poll's list; a held reservation is kept on a backward move (new runner test); the recent-mark read is one function, ge_api/services/zone_stockouts.py, used by the worker store and the runs page; BACKEND_ERROR dropped from the note. Re-read against gcp_batch_runner.py _requeue, zone_stockouts.py and run_groups.py _stockouts_by_group. Earlier: PR 473 review follow-up moved the local runner's Codex and Antigravity file-credential tuples into the shared AGENT_CREDENTIAL_FILES registry consumed by both runtime materialization and evaluation projection. The runner still creates the same UUID-scoped secrets directory and owner-only files, removes the same superseded blob env names, and destroys credentials through the existing terminal cleanup. Re-read against local_runner.py and credential.py; focused runner tests and make check passed. Current main: Continuation kwargs (2026-10-02): local_runner._render_config splits a harness's continuation kwargs off before launch-option admission and admits them only in the registry's shape when the job's continuation record names the harness; read against local_runner.py and ge_core/harbor/continuation.py; test_the_runner_passes_continuation_kwargs_only_when_the_job_recorded_them red then green. Earlier: Earlier: gRPC log noise (2026-09-30): the startup paragraph says ge_worker/__init__.py defaults GRPC_VERBOSITY to ERROR before any submodule imports grpc; re-read against __init__.py and ge_core/grpc_logging.py; test_the_package_sets_error_verbosity_before_grpc_loads red then green. Earlier: In-process Cloud SQL (2026-09-30): the startup paragraph says the control lease connects through connect_one, in-process when GE_API_CLOUD_SQL_INSTANCE is set; re-read against control_lease.py and worker main.py; test_the_lease_connects_in_process_when_env_names_a_cloud_sql_instance red then green. Earlier: Harness release sync (2026-09-30): the Schedules sentence adds harness-release-sync and GE_WORKER_HARNESS_RELEASE_SYNC_INTERVAL_SECONDS (0 disables), read against settings.py and schedules.py. Earlier: Self-hosted alias quant (2026-09-30): studio_admission.py _ALIAS_MATCH also matches a row's legacy_gateway_alias; re-read the admission paragraph (captured waiting set, Studio and run-group passes, ID filters) against studio_admission_for_tick, nothing this note documents changed. Attestation only. Earlier: Test-speed review (2026-09-30): the process_wheels paragraph says its wheel directory is removed at process exit and at once on a failed build; re-read against runner_code.process_wheels; test_a_failing_wheel_build_leaves_no_temp_directory and test_built_wheels_live_until_the_process_exits_then_go. Earlier: Temp leaks (2026-09-29): image_build.TaskImageBuilder with no state dir now registers weakref.finalize to remove its mkdtemp root and removes it when construction fails after mkdtemp; stateful roots keep the journal. Re-read against image_build.__init__/close/cleanup_image_builds; test_task_image_build's two leaves_no_temp_root tests red then green. Earlier: Secret GC schedule (2026-09-29): the startup paragraph names the new weekly secret-gc housekeeping row and its setting (settings.py secret_gc_interval_seconds, service.py JobService.collect_orphaned_secrets); re-read against schedules.py; worker test_schedules and test_durability green. Earlier: PR 551 review (2026-09-29): a local job's finish also sweeps, a throttled call schedules one sweep for the interval's end (_sweep_bundle_cache_later, cancelled in close), and evict_bundles renames aside and restores a directory touched after its scan; re-read against worker service.py and ge_core/bundle.py; test_a_finished_local_job_sweeps_the_bundle_cache, test_a_throttled_sweep_still_runs_once_the_interval_passes, test_a_bundle_reused_after_the_scan_is_put_back_not_deleted and test_a_hit_evicted_between_check_and_touch_is_rebuilt red then green. Earlier: Review round (2026-09-29): _bound_bundle_cache sweeps at most once per _BUNDLE_SWEEP_SECONDS (60 s) instead of on every local launch; test_a_burst_of_local_launches_sweeps_the_bundle_cache_once red (40 sweeps) then green. Earlier: No local task data (2026-09-29): post-publish remap reads admission_view; new bundle cache sweep after local preparation; runtime index sweep without bundle root; re-read against worker service.py _recheck_image_publish, _bound_bundle_cache and _index_task_runtime; worker test_job_submission.py green. Earlier: Zone stock-out placement (2026-09-28): run-group placement section rewritten for gcp_zone_stockouts marks (30-minute STOCKOUT_TTL_SECONDS, cleared on a hold), the ranking order, the compare-and-swap move in either direction, one pass per poll with the candidate-left report, the _INSERT_FAILURE_MARKS wait, the grader phase gate and the delete-timeout release; re-read against placement_observer.py _decide, store.py move_placement_decision/record_zone_stockout, service.py _group_eligible_from, placement.py group_eligible_candidates and gcp_batch_runner.py _place/_probe/_release; worker placement, replay and ge-core runner suites green. Earlier: PR 522 principal ruling (2026-09-28): the shared and control queue names carry the deployment; re-read against main.py and config.py. Earlier: Main VM layer 1 (2026-09-28): process_wheels reads a deployed image's wheels from GE_RUNNER__CODE_WHEELS_DIR (manifest digests checked) before any checkout; the control lease and deployment scope are described in temporal-orchestration.md; re-read against runner_code.py, control_lease.py, main.py, activities.py, service.py and store.py; worker test_control_lease, test_deployment_scope, test_instance_lock and ge-core test_runner_code green. Earlier: mTLS (2026-09-27): the cutover's worker start names GE_TEMPORAL__TLS_* from tls.sh client; live e2e on 2026-09-27 from this worktree over the tailnet (ge-temporal:7233) with per-process client certificates, a disposable copy of ge-dev-pg migrated to 0a0bcd627c72 and namespace ge-e2e (both deleted after): gcpbatch job SUCCEEDED with one agent and one grader Batch job; docker job SUCCEEDED on the host queue; a job cancelled before capacity and one cancelled with its agent VM RUNNING both ended CANCELLED (agent Batch job CANCELLED, no grader); SIGKILL of the worker while the agent was SCHEDULED, then restart, ended SUCCEEDED attempts=1 with one Batch pair; all eight housekeeping Schedules ran through the server's system worker. A second docker task failed on a missing local verifier base image (environment, not the change). Earlier: PR 503 review (2026-09-27): the rollback terminates only JobWorkflow, JobDispatcherWorkflow and HousekeepingWorkflow runs so dataset workflows on the shared server survive, and pauses the housekeeping Schedules by id; re-read against workflows/*.py and schedules.py. Earlier: Temporal job execution (2026-09-25): retitled; the implemented path, start-and-inspect, image-publish hold (now the PREPARE phase keyed by wait_reason), recovery bullets (heartbeat timeout, recover_launch, queue-keyed instance lock, fail-fast latch, cancel-not-terminate and the orphan reconciler) and a new cutover-and-rollback section with its SQL are rewritten against main.py, activities.py, phases.py, workflows/*.py, schedules.py, instance_lock.py, service.py and store.py; worker suite 849 passed on a fresh ge_test_temporal; cutover and rollback rehearsed live on a disposable ge-dev-pg copy. Earlier: Runner code per job (2026-09-23): the automatic runner image recovery section is replaced by 'Runner code ships per job': the toolchain-only image, RunnerCode shipping the worker's wheels to the lane CAS, the bootstrap's digest check, runner_code_unavailable, the Harbor/requirements/bootstrap contract refused at readiness and every launch, and removal of the rebuild queue (migration 63a252230ed3); the custom-agent binding and ticket-414 sentences now say the code ships per job; re-read against runner_code.py, runner_bootstrap.py, runner_contract.py, both batch runners, store.py and service.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): local_runner.py admits a harness version kwarg (_admit_harness_version) before launch-option admission; the worker loop itself is unchanged. Read against adapters/local_runner.py. Earlier: ticket 472 (2026-09-22): the held-job paragraph now says the 45-minute ceiling is applied after the poll and only to a publish still running or being restarted; a completed publish launches whenever the job is first claimed. Re-read against service.py `_recheck_image_publish`. Earlier: Ticket 457 part 3 (remove the local folder, 2026-09-22): once the `job_provider_phases` row is committed, `_remove_shipped_local_output` removes the folder off the event loop, guarded by a digest match against the durable row; a removal failure logs and the next terminalization pass retries. `ge-api docker-output-backfill --remove-shipped` (`remove_shipped_docker_run_outputs`) frees an already-shipped folder the same way, reporting bytes freed per job and in total, `--dry-run` removing nothing. Of the nine worker trust-pipeline suites the prior entry named as reading the folder after the ack, seven needed no change (their reads happen before the ack or never exercise the real removal path); `test_restart.py`'s single-output-directory assertion is replaced with a check that the folder is gone and exactly one `job_provider_phases` row recorded the ship, and `test_live_acceptance.py`'s post-terminal assertions move off local files onto `resolve_trial_stream` (see dataset-loading-pipeline.md). Re-read against service.py (`_ship_local_output`, `_remove_shipped_local_output`, `_discard_run_output`), docker_output_backfill.py (`remove_shipped_docker_run_outputs`) and cli.py (`docker-output-backfill --remove-shipped`); worker suite (843 passed), API test_jobs_api.py/test_job_logs.py/test_trial_artifacts_api.py/test_run_purge_api.py/test_docker_output_backfill.py (all passed), ruff and mypy clean. Earlier: Controller review of the 457 lane build (2026-09-22): the tree rebuilt from the bucket is removed with the wrapper at the terminal ack (it was left behind); re-read against ge_worker/service.py _discard_grading_retry_wrapper. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): when a local-lane trial's folder is gone but its `LOCAL_SHIP_PHASE` digest is recorded, `prepare_grading_retry` (jobs.py) now rebuilds that one trial from `default_storage` into `regrade-sources/<job>-shipped` (`materialise_dir` selected by the new `trial_subtree`, run_outputs.py), rehashes it with the same `bounded_tree_digest` the on-disk path already runs, and refuses the launch on drift from `source_evidence_digest`; a folder still present is read unchanged, and a source with neither folder nor digest gets the existing \"grading retry source outputs are unavailable\" refusal, not a new one; the worker's one call site gained `storage=self._services.storage`. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`), run_outputs.py (`trial_subtree`) and service.py `claim_and_launch`; API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: Ticket 450 (2026-09-22, controller): the live-publication paragraph now notes LiveRelayPush's boundary object for a retried VM that dies before its first step, pointing to the two-VM GCP Batch note for the mechanism; re-read against live_relay.py; ge-core live/relay suite green. Earlier: PR 453 review round 2 (2026-09-21): the held-publish paragraph now says a newer successful run of the workflow id is used before any restart, and that the stored cause is scrubbed and bounded; re-read against ge_worker/service.py (_recheck_image_publish, _newer_publish_succeeded, _restart_image_publish); worker job-submission suite 107 passed. Earlier: ticket 458 (2026-09-21): the held-publish step restarts a retryably failed publish and defers, instead of failing the job; paragraph added and re-read against ge_worker/service.py (_recheck_image_publish, _restart_image_publish); worker suite green. Earlier: PR 451 review round 1 (2026-09-21): gke ships too (one registry), leftover evidence/ blocks an upload, the run folder must be absolute and named for its job, local-lane reads borrow the application storage, the backfill limit counts work done and a commit failure stays inside one job; re-read against run_outputs.py, job_logs.py, docker_output_backfill.py and local_runner.holds_credential_material; API and worker suites 1206 passed. Earlier: ticket 457 controller rework (2026-09-21): the folder is no longer removed (a local regrade and nine trust suites read it), credential material blocks the upload, both cancellation acks ship, one writer serves the worker and the backfill; re-read against ge_worker/service.py (_discard_run_output, _ship_local_output, _finish_cancellation, _retry_cancellation_cleanup), run_outputs.py and docker_output_backfill.py; worker suite 833 passed. Earlier: ticket 457: the docker lane now ships its finished tree to `default_storage` with `put_dir_layered` and records one `job_provider_phases` row (phase=grader, provider=docker) once `exists(digest)` confirms the upload, before removing the local folder -- the same after-ack point batch discards its own scratch trees from; `lane_output_storage_for` (job_logs.py) gained a `LOCAL_SHIP_LANES` branch that opens `default_storage` directly for docker, never the batch handle `phase_storage` parses, and a `ge-api docker-output-backfill` command catches up an unshipped folder without deleting anything; rewrote the stale \"the docker lane's run folder is its record and is never touched\" sentence; re-read against service.py `_discard_run_output`/`_ship_local_output`, job_logs.py `lane_output_storage_for`, run_outputs.py `LOCAL_SHIP_LANES`/`job_output_reference`, and docker_output_backfill.py; worker durability suite green (161 passed), API test_job_logs.py, test_trial_artifacts_api.py and the new test_docker_output_backfill.py green, ruff and mypy clean; found and reported rather than fixed here: nine pre-existing worker trust-pipeline tests (test_restart.py, test_harbor_receipt_replay.py, test_harbor_preactivation_boundary.py, test_harbor_provider_liveness.py, test_harbor_reserved_fields.py, test_harbor_trust_activation.py, test_harbor_child_exit_recovery.py, test_live_acceptance.py, test_criterion_authority.py) read a docker job's local folder immediately after `service.poll()` reaches a terminal state and now fail once that folder is shipped and removed. Earlier: ticket 446: added what the live stream opens on (the task instruction as user step 1, the echo rule, the first-batch decision); re-read against live/publisher.py and live/watcher.py; ge-core live suites green, not a full-suite run. Earlier: ticket 445 D6: the scratch trees are now a slice attested against the shipped manifest; sentence added and re-read against batch_scratch.py. Earlier: ticket 445 second half: the live preview paragraph was rewritten: the worker does no preview work for REMOTE_PHASE_LANES, discards a batch job's phase trees after the terminal ack, and scripts/prune_batch_run_trees.py lists what older builds left; re-read against service.py _refresh_live_previews, _reconcile_terminal_previews and _discard_run_output. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 425 layer B: local_runner.py's OPENAI_COMPATIBLE verifier_env override, previously self-hosted-only, now also fires for a CheaperInference judge route (openai/cheaperinference/<slug>); merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: studio_admission_for_tick's tick now also owns Studio load orchestration for an unloaded/staged candidate -- one load per endpoint at a time (joined, not restarted), never evicting a model a running/admitted job on that endpoint uses, a 15-minute admission-level backstop beyond Studio's own load timeout, and store.fail_studio_load failing a still-PENDING job outright on a load failure or timeout420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: PR 418 r4 CodeRabbit (2026-09-17T02:55:00Z): the runner cancel settles an in-flight relay pull like a status does (test_a_cancel_waits_for_the_in_flight_relay_pull_before_asking_the_runner, red then green; worker durability suite green); live_relay.py declared as a source; then as before: PR 418 r4 (2026-09-17T02:20:00Z): one relay pull is budgeted across trials (MAX_TRIALS_PER_PULL in rotation, MAX_BATCHES_PER_PULL and MAX_PULL_BYTES shared, MAX_DISCOVERY_NAMES without an index) and a cut-off trial is served next lap; five red-then-green relay tests, ge-core, worker durability and API job-log suites green, repo-wide mypy clean; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: 414 layer 1 (PR 416): live modules moved to ge_core.live, one HarnessLiveProfile row per runnable harness, VM live publication through LiveRelayPush on the batch lanes; ge-core CI-style suite 2595 passed, worker test_durability and test_live_acceptance 151 passed (live-acceptance SSE timeout pre-existing on this host), ruff and mypy green; then as before: PR 398 r3: the local runner forwards DOCKER_DEFAULT_PLATFORM to Harbor so amd64-only images build on arm64 hosts (live smoke on a Mac; test red then green); then as before: launch options layer 1 rebased on main (#386): worker-loop unchanged by the stack; chained after the worker single-instance lock attestation; then as before: worker single-instance lock: per-kind flock at startup, tick re-loads rows after a poll rollback; services/worker/tests 874 passed (live-acceptance SSE timeout pre-existing on this host, fails on origin/main too), ruff and mypy green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: Re-attested after 233c-2b launch-path hook and admission gate; then as before: Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP token refresh: 46 focused tests and the real Docker hostile token-realm regression passed; no live cloud claim. Previous evidence: GE-265A: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. PR297 compatibility follow-through: 17 focused protocol and phase-transition tests passed; scoped source readiness regression tests passed. Prior merged evidence: PR297 compatibility follow-through: 17 focused protocol and phase-transition tests passed; scoped source readiness regression tests passed. Prior merged evidence: GE-265B: 101 focused core tests, 54 API admission tests, 30 runner/manifest tests passed; real Docker approved-base, inherited-ONBUILD denial and local-registry tag-repoint proofs passed. No cloud deployment or network-isolation acceptance claimed. Prior merged evidence: 233b: merged main after PR 287 (232a keyless Artifact Registry credentials); ensure_ready keeps the registry-credential step and checks every enabled region's runner image schema once per digest; then as before: 232 conflict resolution preserves GE-265 source builds and registry refresh behavior; pinned google-auth 2.57.0 constructs phase credentials with its default Google STS URL. Prior evidence: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming AWS journal migration a5b4c3d2e106 retained; GE-265 now follows it. Prior incoming evidence: PR 283 merged main after PR 284 (229d admission and web follow-on); journal schema, migration a5b4c3d2e106 and S3 rollback unchanged; then as before: 229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: PR 248 live rerun: the reconcile log line reports released hosts and failed allocations, and a sweep survives one failing allocation (packages/ge-core/tests/test_aws_batch_reconcile.py::test_one_failing_allocation_does_not_stop_the_sweep); services/worker/tests/test_aws_*.py 210 passed with test_durability and test_job_submission; then as before: PR 248 review round one: _launch_aws_jobs drops a group acquisition deadline that has already passed so later-claimed initial-group jobs get their own window (test_late_initial_group_jobs_get_a_fresh_acquisition_window); then as before: PR 239 follow-up (CodeRabbit outside-diff): claim_and_launch rechecks owner suspension right before runner.submit and refuses the unstarted job without charging an attempt (test_job_submission.py); then as before: PR 239: a suspended submitter is refused at claim without charging an attempt and fails its pending image-build spec; a suspension during compose cancels the build (test_image_build_jobs.py, test_job_submission.py); then as before: source-inspection; runtime not re-executed; re-attested for ticket 187 (PR 252), which added a submit-time runner-image schema preflight in gcp_batch_runner.py and registry.py and names the failing predicate in local_runner.read_handle; this page's subject matter is unchanged Incoming main evidence: Merged main 8265a1bd network/auth controls into the source review follow-up. Preserved immutable approvals, isolated BuildKit networking, scoped token renewal, and protocol fences; classified network/client initialization and later-recipe token failures as infrastructure and journaled network cleanup completion. Validation passed 541 focused source/runner/token/API tests and 2 group-retry regressions; 17 Docker/Harbor tests were deselected. Ruff and mypy passed. The prior controller gate at 89adadfb passed 6009 Python tests with 3 skipped. No new live Docker, cloud deployment, or production backfill is claimed. Opus review fixes (2026-09-28): _requeue re-lists positions when the settled candidate is missing from the poll's list; a held reservation is kept on a backward move (new runner test); the recent-mark read is one function, ge_api/services/zone_stockouts.py, used by the worker store and the runs page; BACKEND_ERROR dropped from the note. Re-read against gcp_batch_runner.py _requeue, zone_stockouts.py and run_groups.py _stockouts_by_group. Earlier: PR 473 review follow-up moved the local runner's Codex and Antigravity file-credential tuples into the shared AGENT_CREDENTIAL_FILES registry consumed by both runtime materialization and evaluation projection. The runner still creates the same UUID-scoped secrets directory and owner-only files, removes the same superseded blob env names, and destroys credentials through the existing terminal cleanup. Re-read against local_runner.py and credential.py; focused runner tests and make check passed."
  method: "PR599 fresh resolution and publication visibility (2026-10-02): read all three refresh resolution boundaries in GCP, AWS and compatible_publication, plus the worker post-adoption reason predicate and unchanged original deadline. Missing fresh capability cannot release a hold; only the exact returned missing digest or probe-only reasons retain completed publication validation. Source verification; no new cloud or deployment acceptance claimed. Earlier: Conflict reconciliation: retained both source-backed changes and their validation receipts. agy release row (2026-10-02): the Schedule list says the release sync also reads GitHub for antigravity-cli; read against JobService.sync_harness_releases and adapters/github_releases.py; the runner admits agy's digests pin (local_runner._admit_harness_version); test_schedules green. Earlier: PR599 exact bootstrap and signer rollout: read shared readable-entrypoint equality in both providers and separate runner worker/queue; bootstrap regressions failed before and the provider suites pass368 after. Runtime signing requires dedicated host/daemon/registry identity; no production setup or new VM trial was performed. Earlier: PR599 new hold and AWS fresh evidence (2026-10-01): read _prepare_runner_image new-hold identity/deadline transitions, strict AWS label/provider probes and local refusal snapshots; worker preparation suite passed 27 tests, AWS provenance passed 56, and builder/workflow tests passed after meaningful red regressions. Prior signed live GCP trial remains source-bound to c63; no new VM trial was run. Earlier: PR 599 freshness handoff (2026-10-01): read GCP contract_reason, _prepare_launch_image, _place and _create; the digest is task-local during preparation and local to its placement pass after capture, and each probe uses its own returned contract mismatch. Cold-cache, TTL-expiry, concurrent selection and concurrent contract-result regressions failed before the fix; both GCP suites passed 258 tests after it. Earlier: gRPC log noise (2026-09-30): the startup paragraph says ge_worker/__init__.py defaults GRPC_VERBOSITY to ERROR before any submodule imports grpc; re-read against __init__.py and ge_core/grpc_logging.py; test_the_package_sets_error_verbosity_before_grpc_loads red then green. Earlier: In-process Cloud SQL (2026-09-30): the startup paragraph says the control lease connects through connect_one, in-process when GE_API_CLOUD_SQL_INSTANCE is set; re-read against control_lease.py and worker main.py; test_the_lease_connects_in_process_when_env_names_a_cloud_sql_instance red then green. Earlier: Harness release sync (2026-09-30): the Schedules sentence adds harness-release-sync and GE_WORKER_HARNESS_RELEASE_SYNC_INTERVAL_SECONDS (0 disables), read against settings.py and schedules.py. Earlier: Self-hosted alias quant (2026-09-30): studio_admission.py _ALIAS_MATCH also matches a row's legacy_gateway_alias; re-read the admission paragraph (captured waiting set, Studio and run-group passes, ID filters) against studio_admission_for_tick, nothing this note documents changed. Attestation only. Earlier: Test-speed review (2026-09-30): the process_wheels paragraph says its wheel directory is removed at process exit and at once on a failed build; re-read against runner_code.process_wheels; test_a_failing_wheel_build_leaves_no_temp_directory and test_built_wheels_live_until_the_process_exits_then_go. Earlier: Temp leaks (2026-09-29): image_build.TaskImageBuilder with no state dir now registers weakref.finalize to remove its mkdtemp root and removes it when construction fails after mkdtemp; stateful roots keep the journal. Re-read against image_build.__init__/close/cleanup_image_builds; test_task_image_build's two leaves_no_temp_root tests red then green. Earlier: Secret GC schedule (2026-09-29): the startup paragraph names the new weekly secret-gc housekeeping row and its setting (settings.py secret_gc_interval_seconds, service.py JobService.collect_orphaned_secrets); re-read against schedules.py; worker test_schedules and test_durability green. Earlier: PR 551 review (2026-09-29): a local job's finish also sweeps, a throttled call schedules one sweep for the interval's end (_sweep_bundle_cache_later, cancelled in close), and evict_bundles renames aside and restores a directory touched after its scan; re-read against worker service.py and ge_core/bundle.py; test_a_finished_local_job_sweeps_the_bundle_cache, test_a_throttled_sweep_still_runs_once_the_interval_passes, test_a_bundle_reused_after_the_scan_is_put_back_not_deleted and test_a_hit_evicted_between_check_and_touch_is_rebuilt red then green. Earlier: Review round (2026-09-29): _bound_bundle_cache sweeps at most once per _BUNDLE_SWEEP_SECONDS (60 s) instead of on every local launch; test_a_burst_of_local_launches_sweeps_the_bundle_cache_once red (40 sweeps) then green. Earlier: No local task data (2026-09-29): post-publish remap reads admission_view; new bundle cache sweep after local preparation; runtime index sweep without bundle root; re-read against worker service.py _recheck_image_publish, _bound_bundle_cache and _index_task_runtime; worker test_job_submission.py green. Earlier: Zone stock-out placement (2026-09-28): run-group placement section rewritten for gcp_zone_stockouts marks (30-minute STOCKOUT_TTL_SECONDS, cleared on a hold), the ranking order, the compare-and-swap move in either direction, one pass per poll with the candidate-left report, the _INSERT_FAILURE_MARKS wait, the grader phase gate and the delete-timeout release; re-read against placement_observer.py _decide, store.py move_placement_decision/record_zone_stockout, service.py _group_eligible_from, placement.py group_eligible_candidates and gcp_batch_runner.py _place/_probe/_release; worker placement, replay and ge-core runner suites green. Earlier: PR 522 principal ruling (2026-09-28): the shared and control queue names carry the deployment; re-read against main.py and config.py. Earlier: Main VM layer 1 (2026-09-28): process_wheels reads a deployed image's wheels from GE_RUNNER__CODE_WHEELS_DIR (manifest digests checked) before any checkout; the control lease and deployment scope are described in temporal-orchestration.md; re-read against runner_code.py, control_lease.py, main.py, activities.py, service.py and store.py; worker test_control_lease, test_deployment_scope, test_instance_lock and ge-core test_runner_code green. Earlier: mTLS (2026-09-27): the cutover's worker start names GE_TEMPORAL__TLS_* from tls.sh client; live e2e on 2026-09-27 from this worktree over the tailnet (ge-temporal:7233) with per-process client certificates, a disposable copy of ge-dev-pg migrated to 0a0bcd627c72 and namespace ge-e2e (both deleted after): gcpbatch job SUCCEEDED with one agent and one grader Batch job; docker job SUCCEEDED on the host queue; a job cancelled before capacity and one cancelled with its agent VM RUNNING both ended CANCELLED (agent Batch job CANCELLED, no grader); SIGKILL of the worker while the agent was SCHEDULED, then restart, ended SUCCEEDED attempts=1 with one Batch pair; all eight housekeeping Schedules ran through the server's system worker. A second docker task failed on a missing local verifier base image (environment, not the change). Earlier: PR 503 review (2026-09-27): the rollback terminates only JobWorkflow, JobDispatcherWorkflow and HousekeepingWorkflow runs so dataset workflows on the shared server survive, and pauses the housekeeping Schedules by id; re-read against workflows/*.py and schedules.py. Earlier: Temporal job execution (2026-09-25): retitled; the implemented path, start-and-inspect, image-publish hold (now the PREPARE phase keyed by wait_reason), recovery bullets (heartbeat timeout, recover_launch, queue-keyed instance lock, fail-fast latch, cancel-not-terminate and the orphan reconciler) and a new cutover-and-rollback section with its SQL are rewritten against main.py, activities.py, phases.py, workflows/*.py, schedules.py, instance_lock.py, service.py and store.py; worker suite 849 passed on a fresh ge_test_temporal; cutover and rollback rehearsed live on a disposable ge-dev-pg copy. Earlier: Runner code per job (2026-09-23): the automatic runner image recovery section is replaced by 'Runner code ships per job': the toolchain-only image, RunnerCode shipping the worker's wheels to the lane CAS, the bootstrap's digest check, runner_code_unavailable, the Harbor/requirements/bootstrap contract refused at readiness and every launch, and removal of the rebuild queue (migration 63a252230ed3); the custom-agent binding and ticket-414 sentences now say the code ships per job; re-read against runner_code.py, runner_bootstrap.py, runner_contract.py, both batch runners, store.py and service.py. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 2 (2026-09-23): local_runner.py admits a harness version kwarg (_admit_harness_version) before launch-option admission; the worker loop itself is unchanged. Read against adapters/local_runner.py. Earlier: ticket 472 (2026-09-22): the held-job paragraph now says the 45-minute ceiling is applied after the poll and only to a publish still running or being restarted; a completed publish launches whenever the job is first claimed. Re-read against service.py `_recheck_image_publish`. Earlier: Ticket 457 part 3 (remove the local folder, 2026-09-22): once the `job_provider_phases` row is committed, `_remove_shipped_local_output` removes the folder off the event loop, guarded by a digest match against the durable row; a removal failure logs and the next terminalization pass retries. `ge-api docker-output-backfill --remove-shipped` (`remove_shipped_docker_run_outputs`) frees an already-shipped folder the same way, reporting bytes freed per job and in total, `--dry-run` removing nothing. Of the nine worker trust-pipeline suites the prior entry named as reading the folder after the ack, seven needed no change (their reads happen before the ack or never exercise the real removal path); `test_restart.py`'s single-output-directory assertion is replaced with a check that the folder is gone and exactly one `job_provider_phases` row recorded the ship, and `test_live_acceptance.py`'s post-terminal assertions move off local files onto `resolve_trial_stream` (see dataset-loading-pipeline.md). Re-read against service.py (`_ship_local_output`, `_remove_shipped_local_output`, `_discard_run_output`), docker_output_backfill.py (`remove_shipped_docker_run_outputs`) and cli.py (`docker-output-backfill --remove-shipped`); worker suite (843 passed), API test_jobs_api.py/test_job_logs.py/test_trial_artifacts_api.py/test_run_purge_api.py/test_docker_output_backfill.py (all passed), ruff and mypy clean. Earlier: Controller review of the 457 lane build (2026-09-22): the tree rebuilt from the bucket is removed with the wrapper at the terminal ack (it was left behind); re-read against ge_worker/service.py _discard_grading_retry_wrapper. Earlier: Ticket 457 (regrade reads the bucket, 2026-09-22): when a local-lane trial's folder is gone but its `LOCAL_SHIP_PHASE` digest is recorded, `prepare_grading_retry` (jobs.py) now rebuilds that one trial from `default_storage` into `regrade-sources/<job>-shipped` (`materialise_dir` selected by the new `trial_subtree`, run_outputs.py), rehashes it with the same `bounded_tree_digest` the on-disk path already runs, and refuses the launch on drift from `source_evidence_digest`; a folder still present is read unchanged, and a source with neither folder nor digest gets the existing \"grading retry source outputs are unavailable\" refusal, not a new one; the worker's one call site gained `storage=self._services.storage`. Re-read against jobs.py (`prepare_grading_retry`, `_shipped_trial_dir`), run_outputs.py (`trial_subtree`) and service.py `claim_and_launch`; API test_jobs_api.py (276 passed) and the full worker suite (840 passed) green, ruff and mypy clean. Earlier: Ticket 450 (2026-09-22, controller): the live-publication paragraph now notes LiveRelayPush's boundary object for a retried VM that dies before its first step, pointing to the two-VM GCP Batch note for the mechanism; re-read against live_relay.py; ge-core live/relay suite green. Earlier: PR 453 review round 2 (2026-09-21): the held-publish paragraph now says a newer successful run of the workflow id is used before any restart, and that the stored cause is scrubbed and bounded; re-read against ge_worker/service.py (_recheck_image_publish, _newer_publish_succeeded, _restart_image_publish); worker job-submission suite 107 passed. Earlier: ticket 458 (2026-09-21): the held-publish step restarts a retryably failed publish and defers, instead of failing the job; paragraph added and re-read against ge_worker/service.py (_recheck_image_publish, _restart_image_publish); worker suite green. Earlier: PR 451 review round 1 (2026-09-21): gke ships too (one registry), leftover evidence/ blocks an upload, the run folder must be absolute and named for its job, local-lane reads borrow the application storage, the backfill limit counts work done and a commit failure stays inside one job; re-read against run_outputs.py, job_logs.py, docker_output_backfill.py and local_runner.holds_credential_material; API and worker suites 1206 passed. Earlier: ticket 457 controller rework (2026-09-21): the folder is no longer removed (a local regrade and nine trust suites read it), credential material blocks the upload, both cancellation acks ship, one writer serves the worker and the backfill; re-read against ge_worker/service.py (_discard_run_output, _ship_local_output, _finish_cancellation, _retry_cancellation_cleanup), run_outputs.py and docker_output_backfill.py; worker suite 833 passed. Earlier: ticket 457: the docker lane now ships its finished tree to `default_storage` with `put_dir_layered` and records one `job_provider_phases` row (phase=grader, provider=docker) once `exists(digest)` confirms the upload, before removing the local folder -- the same after-ack point batch discards its own scratch trees from; `lane_output_storage_for` (job_logs.py) gained a `LOCAL_SHIP_LANES` branch that opens `default_storage` directly for docker, never the batch handle `phase_storage` parses, and a `ge-api docker-output-backfill` command catches up an unshipped folder without deleting anything; rewrote the stale \"the docker lane's run folder is its record and is never touched\" sentence; re-read against service.py `_discard_run_output`/`_ship_local_output`, job_logs.py `lane_output_storage_for`, run_outputs.py `LOCAL_SHIP_LANES`/`job_output_reference`, and docker_output_backfill.py; worker durability suite green (161 passed), API test_job_logs.py, test_trial_artifacts_api.py and the new test_docker_output_backfill.py green, ruff and mypy clean; found and reported rather than fixed here: nine pre-existing worker trust-pipeline tests (test_restart.py, test_harbor_receipt_replay.py, test_harbor_preactivation_boundary.py, test_harbor_provider_liveness.py, test_harbor_reserved_fields.py, test_harbor_trust_activation.py, test_harbor_child_exit_recovery.py, test_live_acceptance.py, test_criterion_authority.py) read a docker job's local folder immediately after `service.poll()` reaches a terminal state and now fail once that folder is shipped and removed. Earlier: ticket 446: added what the live stream opens on (the task instruction as user step 1, the echo rule, the first-batch decision); re-read against live/publisher.py and live/watcher.py; ge-core live suites green, not a full-suite run. Earlier: ticket 445 D6: the scratch trees are now a slice attested against the shipped manifest; sentence added and re-read against batch_scratch.py. Earlier: ticket 445 second half: the live preview paragraph was rewritten: the worker does no preview work for REMOTE_PHASE_LANES, discards a batch job's phase trees after the terminal ack, and scripts/prune_batch_run_trees.py lists what older builds left; re-read against service.py _refresh_live_previews, _reconcile_terminal_previews and _discard_run_output. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 425 layer B: local_runner.py's OPENAI_COMPATIBLE verifier_env override, previously self-hosted-only, now also fires for a CheaperInference judge route (openai/cheaperinference/<slug>); merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: 423: studio_admission_for_tick's tick now also owns Studio load orchestration for an unloaded/staged candidate -- one load per endpoint at a time (joined, not restarted), never evicting a model a running/admitted job on that endpoint uses, a 15-minute admission-level backstop beyond Studio's own load timeout, and store.fail_studio_load failing a still-PENDING job outright on a load failure or timeout420: the worker now resyncs the CheaperInference platform catalog every GE_WORKER_CHEAPERINFERENCE_SYNC_INTERVAL_SECONDS (default 6h) via the existing tick loop, syncing immediately at startup only when recorded prices already outrun that cadence, giving the 24h admission freshness window several refresh attempts before it lapses; failures log and back off without raising, a lock keeps two syncs from ever overlapping (ge_worker/service.py, ge_worker/settings.py); five new red-then-green worker tests green, ge-core cheaperinference-sync and litellm-proxy suites green, ruff and mypy clean.; then as before: PR 418 r4 CodeRabbit (2026-09-17T02:55:00Z): the runner cancel settles an in-flight relay pull like a status does (test_a_cancel_waits_for_the_in_flight_relay_pull_before_asking_the_runner, red then green; worker durability suite green); live_relay.py declared as a source; then as before: PR 418 r4 (2026-09-17T02:20:00Z): one relay pull is budgeted across trials (MAX_TRIALS_PER_PULL in rotation, MAX_BATCHES_PER_PULL and MAX_PULL_BYTES shared, MAX_DISCOVERY_NAMES without an index) and a cut-off trial is served next lap; five red-then-green relay tests, ge-core, worker durability and API job-log suites green, repo-wide mypy clean; then as before: 414 layer 3: the worker pulls the relay prefix into the job's output dir on every poll and once more before the terminal seal; _materialise keeps the pulled .ge-live and harbor.log.tail across archive extraction on both batch lanes; the relayed tail is scrubbed on the VM and streamed by the API with the unterminated last line dropped; ge-core, worker durability/live/aws and API job-log suites green, ruff and mypy clean; then as before: PR 422 r2 (head e63d658d, 2026-09-17T00:30:25Z): stale launch retry counters are kept for jobs still pending or running and only dropped for ended jobs; a non-429 client error from the gateway keeps the plain nack instead of the transport budget (Codex P2 x2, two red-then-green worker tests; worker suite green); then as before: PR 422 r1 (head 76d33804, 2026-09-17T00:19:05Z): an exhausted gateway_transport retry fails a regrade at the grader stage and discards its regrade-sources wrapper, and launch retry counters older than the budget are pruned in the gateway sweep (Codex P2 x3, two red-then-green worker tests; worker suite green); then as before: ticket 418 finding 3 (head fbd9f424, 2026-09-17T00:04:28Z): a transient gateway_transport launch failure now retries up to five times with 60/120/240/300 s backoff via defer_unstarted_launch (no charge to the job's attempt budget), one ERROR when the budget is exhausted, the cause kept in last_error; 429 and contract refusals unchanged (three red-then-green worker tests, worker suite 769 green, ruff and mypy clean); then as before: 414 layer 1 (PR 416): live modules moved to ge_core.live, one HarnessLiveProfile row per runnable harness, VM live publication through LiveRelayPush on the batch lanes; ge-core CI-style suite 2595 passed, worker test_durability and test_live_acceptance 151 passed (live-acceptance SSE timeout pre-existing on this host), ruff and mypy green; then as before: PR 398 r3: the local runner forwards DOCKER_DEFAULT_PLATFORM to Harbor so amd64-only images build on arm64 hosts (live smoke on a Mac; test red then green); then as before: launch options layer 1 rebased on main (#386): worker-loop unchanged by the stack; chained after the worker single-instance lock attestation; then as before: worker single-instance lock: per-kind flock at startup, tick re-loads rows after a poll rollback; services/worker/tests 874 passed (live-acceptance SSE timeout pre-existing on this host, fails on origin/main too), ruff and mypy green; then as before: agent reasoning effort: selector effort control and launch plumbing; governed paths otherwise unchanged, web suites 1030 green; then as before: PR345 round 1: docker submit refuses unresolved/ambiguous registry images, stages on_demand approved bases, single-job route freezes too; staging classifies timeouts/missing binary as LocalImageUnavailable and requires linux/amd64 (staging 15, local_runner 2, preflight 28, run_groups 135, worker regrade 1 tests green); then as before: Re-attested after the Docker lane learned to freeze and stage central-registry images; then as before: Re-attested after 233c-2b launch-path hook and admission gate; then as before: Re-attested after merging main into 233c-2a; then as before: Late PR298 GCP credential-origin fix: the public-bootstrap/private-registry regression failed in both phases before repair; 64 focused runner, source-client and token-phase tests now pass. Existing AWS/local scope and private builder intersection remain unchanged. No cloud acceptance claimed. Prior evidence: PR298 central-registry compatibility: 255 focused core tests passed, including private token rotation, both phase failure lifecycles, no-token shared/scratch/public tasks, and exact-host client scoping. No live cloud acceptance claimed. Prior evidence: PR298 GCP token refresh: 46 focused tests and the real Docker hostile token-realm regression passed; no live cloud claim. Previous evidence: GE-265A: 143 focused core tests and 14 real Docker fixtures cover network and token-realm isolation; cloud acceptance remains pending. PR297 compatibility follow-through: 17 focused protocol and phase-transition tests passed; scoped source readiness regression tests passed. Prior merged evidence: PR297 compatibility follow-through: 17 focused protocol and phase-transition tests passed; scoped source readiness regression tests passed. Prior merged evidence: GE-265B: 101 focused core tests, 54 API admission tests, 30 runner/manifest tests passed; real Docker approved-base, inherited-ONBUILD denial and local-registry tag-repoint proofs passed. No cloud deployment or network-isolation acceptance claimed. Prior merged evidence: 233b: merged main after PR 287 (232a keyless Artifact Registry credentials); ensure_ready keeps the registry-credential step and checks every enabled region's runner image schema once per digest; then as before: 232 conflict resolution preserves GE-265 source builds and registry refresh behavior; pinned google-auth 2.57.0 constructs phase credentials with its default Google STS URL. Prior evidence: GE-265 source and diff inspection; required pre-push gate passed 5746 tests and 5 real Docker fixtures passed at 9629666. This update records source-build behavior and its deployment limits; no live Terminal Bench cloud run is claimed. Incoming AWS journal migration a5b4c3d2e106 retained; GE-265 now follows it. Prior incoming evidence: PR 283 merged main after PR 284 (229d admission and web follow-on); journal schema, migration a5b4c3d2e106 and S3 rollback unchanged; then as before: 229d follow-on: deployment-wide AWS RUNNING cap (AwsBatchSettings.max_running_jobs, test_aws_running_jobs_are_capped_deployment_wide), slot ceiling evaluated before matrix expansion (test_aws_ceiling_refuses_before_resolving_sandboxes_or_expanding_the_matrix), disk reservation from recorded image bytes, lanesUnknown gates Run, accepts_drafts lane registry column hides draft-refusing lanes; touched governed sources re-verified by their focused suites (330 passed) and web vitest (82 passed); then as before: PR 248 live rerun: the reconcile log line reports released hosts and failed allocations, and a sweep survives one failing allocation (packages/ge-core/tests/test_aws_batch_reconcile.py::test_one_failing_allocation_does_not_stop_the_sweep); services/worker/tests/test_aws_*.py 210 passed with test_durability and test_job_submission; then as before: PR 248 review round one: _launch_aws_jobs drops a group acquisition deadline that has already passed so later-claimed initial-group jobs get their own window (test_late_initial_group_jobs_get_a_fresh_acquisition_window); then as before: PR 239 follow-up (CodeRabbit outside-diff): claim_and_launch rechecks owner suspension right before runner.submit and refuses the unstarted job without charging an attempt (test_job_submission.py); then as before: PR 239: a suspended submitter is refused at claim without charging an attempt and fails its pending image-build spec; a suspension during compose cancels the build (test_image_build_jobs.py, test_job_submission.py); then as before: source-inspection; runtime not re-executed; re-attested for ticket 187 (PR 252), which added a submit-time runner-image schema preflight in gcp_batch_runner.py and registry.py and names the failing predicate in local_runner.read_handle; this page's subject matter is unchanged Incoming main evidence: Merged main 8265a1bd network/auth controls into the source review follow-up. Preserved immutable approvals, isolated BuildKit networking, scoped token renewal, and protocol fences; classified network/client initialization and later-recipe token failures as infrastructure and journaled network cleanup completion. Validation passed 541 focused source/runner/token/API tests and 2 group-retry regressions; 17 Docker/Harbor tests were deselected. Ruff and mypy passed. The prior controller gate at 89adadfb passed 6009 Python tests with 3 skipped. No new live Docker, cloud deployment, or production backfill is claimed. Current main: Continuation kwargs (2026-10-02): read against local_runner._render_config and _continuation_applied."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/temporal-orchestration.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
implements:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
supersedes:
  - ".notes/runbooks/worker-loop.md"
covers:
  - "scripts/prune_batch_run_trees.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "services/worker/src/ge_worker/*.py"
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
AWS candidate ranking applies the set before its per-tick limit.

The runner selects local Docker or GCP Batch through configured adapters.
The [AWS lane](../architectures/aws-batch.md) adds separate acquisition,
dispatch and polling; the poll holds the job row FOR NO KEY UPDATE so the grader
allocation journal's foreign-key inserts never wait on it (PR 248). Harbor
owns task execution and grading; the worker owns durable coordination. Run-group
retries retain the original physical execution and link its replacement.

The local runner persists job configuration, a durable handle, and Harbor output
so status and collection survive a worker restart. The GCP Batch VM runner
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
paths while rejecting caller-supplied paths. The bindings travel in the ge-core
wheel each batch job ships, so a VM always runs the launching worker's registry.
Execution still runs through Harbor. Cloud and GUI acceptance remain
separate gates.

While a trial runs, `ge_core.live.publisher` publishes a live ATIF preview into
the trial's `.ge-live/` directory by tailing the agent's log. The tail,
publisher, watcher and cost estimate moved from `ge_worker` into ge-core in
ticket 414 because a batch VM runs only ge-core (installed per job since
2026-09-23; see below). Which
projector folds a harness's log into steps is one `HarnessLiveProfile` row per
runnable harness (`ge_core.native_projection_registry`;
`test_every_runnable_harness_has_a_live_profile` fails on a missing row) rather
than a growing if-chain: Codex reads its rollout JSONL tree with
`agent/codex.txt` (exec JSONL) as the declared fallback; goose, claude-code
(stream-json) and grok-build fold their own `agent/<name>.txt` in place, since
Harbor's goose ATIF otherwise collapses a whole run into one oversize step
(tickets 181, 414). Most harness logs never echo the prompt they were started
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
publisher over the shared job directory. On gcpbatch and awsbatch the VM runs
the same watcher beside Harbor (`ge_core.live.vm.VmLivePublication`, agent
phase only, one-second tick) and `LiveRelayPush` mirrors each durable step
batch, the meta and a bounded `harbor.log` tail to `jobs/<job>/agent/live/` in
the lane's named object store. On a fresh push's first sync, if the store
already holds a prior sequence for that trial, it writes one boundary object
first (no steps, `restart: true`) -- ticket 450, covering a retried VM that
dies before its own first step; the two-VM GCP Batch note has the detail.
On those lanes the worker does no preview work
at all (ticket 445): `_refresh_live_previews` and `_reconcile_terminal_previews`
return at once for a lane in `REMOTE_PHASE_LANES`, and the API reads the bucket
itself (`LiveRelayReader`), for the trial stream, the job's live-trial list and
the `harbor.log.tail` that `GET /jobs/{id}/logs` streams while a batch job runs.
The tail is scrubbed on the VM before it is pushed. The worker's relay pull, its
rotation cursor and the stash around `_materialise` are deleted
(`test_a_batch_lane_job_gets_no_preview_work_from_the_worker`). After the
terminal ack, `_discard_run_output` asks the runner to `discard_output`: a batch
job's extracted phase trees were scratch for ingest (a slice without a trial's
large outputs, attested against the shipped manifest; see the GCP lane note),
the bucket is the record, and only `handle.json` stays
(`test_a_finished_batch_job_discards_its_local_trees`). A local lane's
`_ship_local_output` (ticket 457) uploads `LocalHarborRunner.job_dir`,
`<work_dir>/<job>` (`jobs/<job>` beside `harbor.log`, laid out like a batch phase
tree so the same readers serve it), to `default_storage` with
`put_dir_layered` and, once `exists(digest)` confirms it, records one
`job_provider_phases` row (`LOCAL_SHIP_PHASE`, provider = the job's lane)
(`test_a_finished_docker_job_records_a_provider_phase_row_with_its_digest`, which
now also asserts the folder is gone). Once that row is committed,
`_remove_shipped_local_output` removes the folder off the event loop, but only
while the durable row still names the digest just verified (a later ship's
differing digest keeps it); a removal failure logs and the next terminalization
pass retries it. A regrade of a local-lane trial builds a `type: local` source
when the folder is still there, and `prepare_grading_retry` (`jobs.py`) rebuilds
just that trial
from the bucket into `regrade-sources/<job>-shipped` (`materialise_dir`, selected
by `trial_subtree`; `_discard_grading_retry_wrapper` removes that tree with the
wrapper at the terminal ack) and rehashes it with the same `bounded_tree_digest` the
on-disk path already runs, refusing the launch if it drifts from
`source_evidence_digest`; a folder still present is read unchanged, and neither
folder nor digest is the same `grading retry source outputs are unavailable`
refusal as a source with no output at all. `ship_run_folder` (`run_outputs.py`)
is the one writer, used by the worker and the backfill. It acts only when
`output_dir` is `<job_dir>/jobs/<job_id>`
(`local_run_folder`), absolute and with `<job_dir>` itself named for the job: a CLI
import's `output_dir` is a snapshot under
`bundles/trial-artifacts`, whose grandparent is the whole bundle store
(`test_a_docker_job_outside_a_run_folder_is_neither_shipped_nor_removed`). It
refuses a folder that still holds `secrets/`, a `.secrets.orphan-*`, or `evidence/`
(its `.harbor-state-*/hmac.key` can forge the END contract), all of which
`discard_secrets` removes and an interrupted cleanup leaves (`holds_credential_material`,
`test_a_run_folder_still_holding_credentials_is_never_uploaded`). An unconfirmed
or failing upload records nothing and does not fail the job
(`test_a_docker_upload_keeps_its_folder_until_exists_confirms_it`,
`test_a_docker_upload_failure_keeps_the_folder_and_the_job_still_succeeds`). Both
cancellation acks ship too (`test_a_cancelled_docker_job_ships_its_run_folder`).
`LOCAL_SHIP_LANES` is `WORKER_LOCAL_ENVIRONMENTS` (docker and gke, both
`LocalHarborRunner`), now defined once in `run_outputs.py`. For those lanes
`lane_output_storage_for` lends the application's own storage without its `close`
(`_Lent`), never the batch handle `phase_storage` parses and never a fresh
`GcsStorage`, whose constructor validates the bucket, so `job_output_reference` and the
run-folder routes read the shipped tree on a host that does not hold the folder.
`ge-api docker-output-backfill` uploads finished local-lane jobs that have a run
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
hold is skipped. Trees an older build left behind are
listed, with sizes, by `scripts/prune_batch_run_trees.py` (dry run unless
`--apply`; terminal, ingested jobs whose trees have a recorded digest only). `.ge-live/meta.json`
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
`harbor_job_config` names. `evict_bundles` renames a directory aside before
deleting it and puts it back when a launch reused it after the scan; a hit that
finds its directory gone rebuilds it. A filesystem error is logged and the launch goes on.
The runtime index sweep calls `backfill_task_runtime` without a bundle root.

## Start and inspect

Use the [isolated development stack runbook](isolated-worktree-dev-stack.md)
for environment, database, and port selection before starting services. The worker
entrypoint reads settings from the environment, not `--concurrency` or
`--log-level` command-line flags:

```bash
uv run python -m ge_worker.main
```

It serves the task queues in `GE_WORKER_SERVES` (default all three: `ge-runs.<deployment>`,
`ge-runs-local-<id>` named by `<runner_work_dir>/.host-queue-id`, `ge-runs-control.<deployment>`) on `GE_TEMPORAL__ENDPOINT` and
namespace, and on the control queue it creates or updates the Schedules
(`schedules.housekeeping`; the list is in temporal-orchestration.md, including the
weekly vault orphan sweep `secret-gc`, `GE_WORKER_SECRET_GC_INTERVAL_SECONDS`, 0
disables, and the hourly `harness-release-sync` (npm, plus GitHub releases for antigravity-cli),
`GE_WORKER_HARNESS_RELEASE_SYNC_INTERVAL_SECONDS`, 0 disables) and starts the dispatcher. Before polling any queue it checks schema currency and
verifier image parity, and takes an instance lock per exclusive queue. Importing
`ge_worker` first defaults `GRPC_VERBOSITY` to ERROR (`ge_core.grpc_logging`), so the
gRPC C core's info lines, such as fork_posix on each subprocess, stay out of the log. The control
lease's own connection goes through `ge_api.db.cloud_sql.connect_one`, so with
`GE_API_CLOUD_SQL_INSTANCE` set it opens Cloud SQL in-process like the engine.

A job held on an image publish has `wait_reason='image_publish'` and sits in
the PREPARE phase: `job_prepare` looks at the dataset's images workflow
(`images_workflow_id(<org>)` of the task or draft, its latest run) every 10 seconds. Still
running keeps the job waiting. A finished publish remaps the job's images, and the job then waits for capacity. A
failed publish fails the job with the activity's own cause, unless that cause is
retryable (`CONNECTIVITY_ERRORS`, ticket 458); then the publish is started again
and the job keeps waiting, bounded by the 45-minute ceiling from submit
(`IMAGE_PUBLISH_WAIT_CEILING`). The ceiling only bounds a publish still running
or being restarted (472). A Temporal outage leaves the job waiting with the
error in `last_error` and looks again after `retry_backoff_seconds`. The cause is scrubbed and cut to 1000 characters. A
deferred registry probe (`wait_reason='sandbox_preflight'`, 427) resolves in the
same step.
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
until headroom frees up.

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
following the runner's own start (R4). The non-reserving path (reserve_first off,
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

When no candidate has room for even one VM, `GcpBatchRunner._place` no longer
creates an unbound Batch job to wait SCHEDULED (ticket 183, removing
`_unbound_position`): a global-quota bind waits for the next wave exactly
like the stall-mover above, and a genuine regional exhaustion refuses
promptly with `placement_no_capacity`, retryable, naming the binding metric
(`ge_core.gcp_batch.placement.binding_metric`). That refusal now follows only a
full pass whose re-ranked answer offered nothing untried. A reservation insert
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

- A dead worker's step moves to another process after its heartbeat timeout
  (`GE_WORKER_ACTIVITY_HEARTBEAT_SECONDS`, default 120). SIGTERM stops polling
  and gives a step in flight one heartbeat timeout to finish; Harbor children and
  Batch VMs keep running, and the next worker's workflow
  adopts them. A launch interrupted before its handle is recorded goes through
  `job_recover_launch`: it adopts a local handle, waits while the runtime may
  be live, fails an exhausted row, or returns the row to the queue.
- One process per exclusive queue per work dir (`ge_worker.instance_lock`):
  startup takes an exclusive `flock` on
  `<runner_work_dir>/.worker-locks/<queue>.lock` for the host queue and the
  control queue it serves, before the schema gate. A second process on either
  exits 1 naming the holder pid; any number may serve the shared `ge-runs.<deployment>`.
- A `WorkerFailFast` raised inside an activity (stale schema state) stops the
  worker with exit 1 rather than retrying, so a restart reloads the schema.
- A stuck job: `temporal workflow cancel` its `job-<id>`, never `terminate`. A
  terminated or lost workflow is found by the `orphan-reconcile` Schedule, which
  clears `workflow_run_id` so the dispatcher starts a fresh one from the row.
- Missing task bytes or incompatible schema require fixing the authoritative
  artifact or migration state before retrying.
- Capacity, credential, agent, and verifier failures must retain their structured
  stage and reason. Consult job/provider evidence rather than interpreting a
  queue status as proof that a model was reached.
- Job retries are diagnosed from persisted lineage and the job's workflow
  history in Temporal Web.
- 182: a runner's `failure_retryable` is narrowed, never trusted verbatim.
  `_record_terminal_failure` consults `ge_core.retry_policy.RETRY_POLICY_REGISTRY`
  (also consumed by `run_group_retries.py`) keyed by `(failure_reason,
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

Cutover is one stop-and-adopt with no period where both engines run.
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
   running, then pause each `HousekeepingWorkflow` Schedule listed in `schedules.py`:
   ```
   temporal workflow terminate --query "ExecutionStatus='Running' AND WorkflowType IN ('JobWorkflow','JobDispatcherWorkflow','HousekeepingWorkflow')"
   temporal schedule toggle --pause --schedule-id <id>
   ```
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

## AWS registry credential maintenance

The worker injects a PostgreSQL advisory lock into registry credential
maintenance, serializing refresh across worker processes. The AWS runner checks
freshness at readiness, reconcile and before Batch submission. Refresh errors
do not prevent orphan cleanup; already queued jobs can still suffer an expired
registry-token pull failure during a worker outage.

## Per-task source builds (GE-265)

Opted-in bundles (`[metadata.ge] image_policy = "on_demand"`) use
`SourceDockerEnvironment` in the shared GCP/AWS Batch phase runner. Each Harbor
environment builds on its execution VM before starting services. A recipe failure
belongs to that trial and leaves sibling trials runnable. Inspect the trial's
`image-build-environment.jsonl` or `image-build-tests.jsonl` for scrubbed build output.
The phase runner retries cleanup from private journals after Harbor exits.
Successful builder, network, and image removals are journaled before proceeding to later
resources. Recovery accepts an already-removed builder only after a successful
builder inventory confirms its absence; failed inventory retains pending cleanup.
Cleanup failure is reported alongside the original error while retaining uploaded
evidence and any existing failure/cancellation status.

Network initialization, builder creation, and explicit bootstrap failures or
timeouts produce retryable `task_image_build_setup_failed` outcomes. Scoped client
and registry-token setup before any later recipe has the same classification,
including a deadline expiring during that setup. Recipe failures and recipe execution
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

## Immutable source dependencies (GE-265B)

Before staging images, each phase checks manifest mappings against the immutable
task bundle. Uploaded output includes `source-image-approvals.json` with the task
archive digest and approved dependencies; build receipts retain local image IDs.
See [source image approval](../../docs/source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.

A new runner refuses protocols 1 and 2 after materializing an on-demand source task, before image staging or Harbor. Shared-image protocol-1 and protocol-2 jobs can finish. Drain legacy source jobs before deploying this upgrade because their frozen older runner images cannot gain the new controls through a worker update.


## Isolated source-build networking (GE-265A)

A source builder records network_created before any helper/network allocation. Cleanup removes BuildKit first, then its owned namespace/proxy/network, and retries partial startup through the private journal. Network setup failure stays a named, retryable infrastructure error; cleanup failure preserves evidence and the original phase failure/cancellation. No global Docker prune is involved. A builder with no state directory keeps its root in the system temp directory, where no journal scan can find it, so that root is removed when the builder object is released (and on a failed construction), even after a cleanup failure; a builder with a state directory keeps the journal for `cleanup_image_builds`.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or AWS/local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. AWS source phases refresh repository pull tokens through a private expiring file
owned by the trusted phase process; ECS/WIF credentials do not enter Harbor.
Only approved dependencies at the bootstrap registry origin enable this channel.
Every recipe/import validates its host and expiry before copying the token into
the private Docker config. Renewal failure cancels Harbor and fails the phase;
all exit paths remove the file outside uploaded artifacts. Shared, scratch and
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
staged-unknown cases passed afterward. See `docs/testing/linux-ci-diagnosis.md`.

### Durable cancellation handoff

A cancellation lane can publish Harbor terminal evidence before completing all
cleanup. A second worker may claim that still-pending cancellation row during
this handoff. Once `terminal_status` is durable, it reuses the retained terminal
handle and existing terminalization path; it must not call `runner.cancel` again.
The cancellation lane continues to own cleanup and retries rather than excluding
these rows and stranding their unfinished work.


## Runner code ships per job (2026-09-23)

The batch runner image carries only the toolchain: the pinned Harbor wheels,
ge-core's locked dependencies, the Docker CLI plugins, deno and
`/opt/ge/runner_bootstrap.py`. ge-core itself is the launching worker's own:
`ge_core.runner_code.process_wheels` builds ge-core and its workspace members
from the worker's checkout once per process into a temp directory it removes at process
exit, or at once if the build fails, and `RunnerCode.env` puts each wheel
in the lane's CAS by digest (skipped when `exists`) and names them in
`GE_CODE_STORE` / `GE_CODE_WHEELS` on the Batch job. GCP uses the batch bucket
(`gs://<bucket>`); AWS uses `s3://<bucket>/inputs`, which the phase role already
reads. The bootstrap downloads each wheel with the VM's own identity, refuses one
whose bytes do not hash to its digest, installs it with `pip --no-deps --no-index`
and execs the phase module. A deployed image carries the wheels it was built
with under `/opt/ge/runner-code` with a digest `manifest.json`
(`GE_RUNNER__CODE_WHEELS_DIR`), and `process_wheels` reads them from there
before any checkout; a wheel that does not match its manifest digest is refused.
A worker with neither fails the phase `runner_code_unavailable`, non-retryable,
before any Batch job exists.

The worker and VM therefore always agree on the manifest. The image contract
(`ge_core.runner_contract`) covers the toolchain: Harbor commit, exported
requirements, bootstrap bytes and the batch-runner Dockerfile recipe. The image
records them as `ge.harbor.commit`, `ge.requirements`, `ge.bootstrap` and
`ge.recipe`. Code-only changes ship per job without rebuilding the image.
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
Fresh GCP launch probes HEAD the selected tag or digest without registry caches. Each placement pass keeps its freshly checked immutable image through Batch creation; TTL expiry or another task's probe cannot change that selection. The next preparation still checks the configured reference.
Replacement contract tags and digests receive the same availability check;
immutable metadata remains cached only after availability is proven.
Fresh AWS probes hold on unreadable labels or provider metadata and check the
selected immutable manifest without caches. Missing images remain repairable;
ordinary readiness retains its existing cached policy. A new preparation hold
clears the prior completed workflow, run and digest once. Registry recovery and
workflow assignment preserve that boundary's original 45-minute deadline;
transient retries of an active build retain its exact run identity.
AWS records staged-phase preparation holds and credits their elapsed time once
to the startup deadline, including submission recovery. Expired startup budgets
cannot be revived by preparation.
The build worker accepts only its deployed checkout HEAD as the requested
source revision before cloning or executing requested source. An existing
trusted receipt for the same contract remains reusable across code revisions;
new builds require coordinated worker and orchestrator revisions.

Live GCP acceptance on source `fc1b6581f` rebuilt the configured stale `c68304dd`
runner into `ad3148c3`, retained the preparation hold across a worker restart,
and reused that digest for both phases of corrected NOP trial `0cc20e47`.
Both VMs succeeded, the trial scored 1.0, the secret was deleted, and both
reservations were released. The first fixture lacked `/tests/test.sh`; its
test-only image was corrected before this trial. This is GCP evidence; no AWS
VM trial was run. This acceptance predates signed v2 receipts.


Launches prepare missing or incompatible GCP/AWS toolchain images automatically.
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
again before admission. Launch guards refresh image probes independently of
the readiness cache. A completed hold clears its deadline and error, so a later
phase starts a fresh bounded wait. Phase preparation configuration errors
cancel and terminalize the job after its runtime confirms that it stopped.
GCP recovers an already-accepted intended Batch job before guarding new creates.
Runner holds retain the durable handle's agent or grader phase in progress.

`RunnerImageActivities` first inspects the provider's contract-specific tag in
the configured repository. It resolves the tag to a digest, then verifies that
immutable image's linux/amd64 platform, toolchain labels, and provider bootstrap
entrypoint. A registry outage or permission error retries inspection; it does
not count as a missing image. A compatible publication is reused.
Only manifest-specific absence diagnostics trigger a build; unrelated HTTP 404s
remain registry faults. AWS preparation considers only enabled regions and
retains their original configured repository after adopting a digest.

When the publication is absent, the activity clones a temporary clean source
snapshot of the requester's committed revision under
`GE_RUNNER_PUBLICATION__BUILD_WORK_DIR` (default `.ge-data/runner-builds`)
and confirms its contract before calling `build_batch_runner_image.py`.
Docker uses the independent `GE_RUNNER_PUBLICATION__DOCKER_HOST` setting;
unset selects the dedicated builder's local daemon. The resulting
contract-specific tag does not overwrite another
branch's toolchain. The activity verifies the pushed digest before returning it.
Uncommitted toolchain changes cannot be published under a commit's identity.
Each attempt has a 30-minute limit; three attempts with five-minute backoff must
fit inside 45 minutes. The activity heartbeats during builds and slot waits.

Hosted control-plane images carry `/opt/ge/runner-code/runner-contract.json`,
selected by `GE_RUNNER_METADATA`. It records the build's source commit and
expected toolchain even though the runtime has no repository checkout. The
descriptor must contain a nonempty string contract; incomplete metadata raises
a configuration error before image compatibility checks can be skipped. The
contract includes `ge.recipe`, the batch-runner Dockerfile hash, alongside
Harbor, dependency and bootstrap labels. Code-only changes still ship per job.
Signed v2 publications require the runtime public PEM and the builder's separate
private PEM, configured once as described in
[runner-build setup](../../infra/beast/runner-publications.md). Missing or mismatched
keys refuse preparation before evaluation attempts. The public key fingerprint
scopes both workflow IDs, so legacy unsigned results and old signing authorities
cannot block a new build. Both completed build results and queried publications
must verify against runtime trust outside Temporal. Runner builds now route to
`GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE`; receipt storage remains on the dataset
queue. Run `ge_orchestrator.runner_main` with the private PEM on a dedicated
trusted host and Docker daemon with runner-only registry credentials. The catalog
worker refuses signing configuration and must use a separate dataset registry.
Process or Unix-user separation on a shared Docker host is insufficient;
production isolation must be provisioned before enabling signing.
The first launch after this contract extension needs a new publication unless
one already exists. Manual `make build-batch-runner` remains an operator tool,
not a required launch step.

Apply migration `c81a9e20f601` and deploy API, evaluation worker, catalog orchestrator, dedicated runner builder
and web together. Deploy the AWS worker IAM additions before using an adopted AWS
image, including PassRole for the estate's agent, grader and registry execution
roles. Downgrade clears preparation holds on finished jobs and refuses while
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
