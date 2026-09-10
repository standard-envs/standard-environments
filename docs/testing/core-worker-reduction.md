# Core and worker assertion audit

This second pruning pass compares assertions and production branches at baseline
`5276f525`. It removes 22 test definitions / 22 collected cases from the three
largest assigned files. Every removed production assertion either already exists
in a stronger retained test or was added to that test. No production code changes,
parameter values, real-process regressions, SQL concurrency scenarios, or
credential/provider boundary cases were removed.

| File | Definitions before → after | Collected cases before → after |
| --- | ---: | ---: |
| `packages/ge-core/tests/test_gcp_batch_runner.py` | 178 → 171 | 184 → 177 |
| `packages/ge-core/tests/test_local_runner.py` | 96 → 90 | 131 → 125 |
| `services/worker/tests/test_durability.py` | 123 → 114 | 156 → 147 |
| Total | 397 → 375 | 471 → 449 |

## Removed cases and retained evidence

Names below are within the named file. “Added” identifies assertions transferred
from the removed case, rather than a weaker pre-existing check being credited as
complete coverage.

### GCP Batch runner

| Removed test | Retained test(s) and assertion-level reason |
| --- | --- |
| `test_fake_batch_runs_only_a_job_bound_to_its_held_reservation` | Only invoked `FakeBatch` and `FakeReservations`; no production runner/client. `test_reserve_first_holds_capacity_before_the_batch_job`, `test_google_batch_job_binds_the_exact_reservation_and_its_zone`, and `test_a_bound_running_job_consumes_then_releases_exactly_once` retain production reservation, zone, consumption and release checks. The fake's simulated provider policy is not a separate product contract. |
| `test_fake_in_use_count_tracks_manual_state_changes` | Only tested the fake's assignments. `test_google_reservation_insert_is_exclusive_and_reports_in_use` checks the real client translating provider in-use counts; `test_a_bound_running_job_consumes_then_releases_exactly_once` checks the runner requires actual consumption evidence. |
| `test_spot_phases_do_not_hold_on_demand_reservations` | `test_spot_phases_follow_the_candidate_order_without_reservations` checks SPOT, no reservation, no zone pin, and no reservation attempts, then repeats the invariant after a real runner candidate advance. |
| `test_a_deciding_handle_exists_before_any_batch_job` | Constructed a model and round-tripped its own assigned values. `test_submit_writes_a_deciding_handle_and_status_places_it` checks production emits and persists the deciding state before external creation; `test_a_crash_after_advance_pending_creates_exactly_the_target` checks persisted target recovery after deleting the local handle. Schema version 2 remains asserted by `test_submit_stages_manifests_secret_and_a_private_agent_job`. |
| `test_an_older_phase_record_schema_ignores_newer_fields` | Added the unknown nested phase field and its non-retention/name assertions to `test_an_older_worker_reads_a_handle_with_newer_fields`, which now checks compatibility of the complete persisted handle and its nested phase together. |
| `test_a_matching_manifest_schema_label_proceeds` | Added RUNNING and exactly-one-request assertions to the initial matching-schema launch in `test_a_stale_manifest_schema_label_fails_the_grader_phase`. The retained lifecycle then changes that schema and proves grader refusal and durable error reporting. |
| `test_a_tag_the_registry_will_not_resolve_still_launches_by_tag` | `test_an_unresolved_tag_skips_the_schema_check_and_launches_the_tag` injects the same `ImageResolveError`, proves tag fallback, and fails if schema lookup is attempted. Added the exactly-one-request assertion. The separate plain `ValueError` and fail-closed sidecar tests remain. |

### Local runner

| Removed test | Retained test(s) and assertion-level reason |
| --- | --- |
| `test_harbor_resolution_is_deferred_until_first_submit` | `test_failed_readiness_recovers_after_harbor_is_installed` also constructs the runner before Harbor exists, then additionally exercises a failed readiness probe before installation and successful real submission. |
| `test_a_successful_run_reaches_succeeded` | Added finished-at and removed-runtime-record assertions to `test_the_run_is_non_interactive`, which already launches the same real successful child and checks its actual argv includes `--yes`. |
| `test_read_handle_tightens_a_legacy_owner_owned_regular_file` | `test_legacy_handle_upgrade_never_fsyncs_its_read_only_descriptor` has the same real 0644 file, equality and 0600 mode assertions, plus a failing fsync seam to protect platforms rejecting read-only descriptor fsync. |
| `test_a_platform_run_inherits_no_provider_credential` | `test_host_secrets_are_not_inherited_by_harbor` populates the same complete `PROVIDER_ENV_SURFACE`, adds AWS/GitHub/database/SSH secrets, and asserts the exact output is only PATH. Docker context allowlist tests remain separate. |
| `test_explicit_safe_job_env_still_reaches_harbor` | `test_allowed_model_selector_is_consumed_by_pinned_rewardkit` uses the identical codex/gpt-5.2 mapping and exercises the actual pinned consumer. Added both exact child-environment assertions. |
| `test_claude_selector_reaches_harbor_from_a_raw_jobspec` | Added the exact `claude-code` judge assertion to `test_every_judge_backend_takes_its_reviewed_models`. `_child_env` validates each name/credential shape then merges the mapping; it has no model-dependent judge branch. The standalone/model-only and future-value cases in `test_selector_values_are_injected_as_given_not_re_reviewed` remain. |

### Worker durability

| Removed test | Retained test(s) and assertion-level reason |
| --- | --- |
| `test_job_submission_has_a_durable_cancellation_intent` | Only asserted `hasattr(JobSubmission, "cancel_requested_at")`. `test_cancel_intent_survives_worker_crash_without_duplicate_spend` persists the intent, expires the lease, recovers cancellation, and asserts no extra submission, no spent attempt and actual cleanup. |
| `test_a_launch_failure_returns_the_job_to_the_queue` | Added the pending-before-exhaustion, per-attempt count, and original error assertions to `test_giving_up_on_a_launch_destroys_the_credential_material`. |
| `test_a_launch_that_keeps_failing_eventually_gives_up` | The same bounded launch-failure sequence already exists in `test_giving_up_on_a_launch_destroys_the_credential_material`. Added the exact final attempt budget assertion; cleanup is checked too. |
| `test_two_workers_do_not_claim_the_same_job` | Despite its name, called `store.claim` twice in one session. `test_concurrent_workers_serialize_running_capacity` uses two actual sessions/workers concurrently and checks two running rows and two submissions. Added distinct submitted job-ID count so duplicate launches cannot satisfy the count assertion. |
| `test_a_job_with_no_wanted_digest_is_claimed_as_before` | `test_concurrent_workers_serialize_running_capacity` enqueues ordinary jobs with no digest and requires successful claims/launches; the separate missing-build and successful-build admission cases remain. Production `store.claim` has one explicit NULL-digest bypass, exercised by these ordinary launches. |
| `test_heartbeat_extends_a_long_running_job` | `test_live_preview_failure_never_interrupts_job_heartbeat` already contains the same status/lease assertions with the extra watcher failure. `test_blocking_live_preview_cannot_delay_heartbeat_or_cancellation` additionally proves successful heartbeat while a real watcher thread remains blocked. |
| `test_an_ingest_failure_retries_rather_than_losing_results` | `test_terminal_processing_retry_never_relaunches_paid_work` injects a collection error, commits retry state, expires the lease, restarts the service and checks one paid run/one stored trial. Added first-retry terminal status and original collection-error assertions. All success/failure × collection/real-aborted-SQL-transaction cases remain. |
| `test_a_failed_job_still_keeps_the_trials_it_produced` | Added exact stored-trial count and persisted terminal status to `test_a_finished_job_discards_its_credential_material`, which already ingests a real result under SUCCEEDED/FAILED/CANCELLED and checks cleanup. Failed-result persistence is also checked after restart in the terminal-processing matrix. |
| `test_terminal_poll_retires_live_preview_state` | Added initial running poll, preview drain and exact retired-path assertion to `test_terminal_ingest_reconciles_live_preview_with_database_trial_ids`. One preview lifecycle now checks both retirement and terminal reconciliation to actual SQL trial IDs. |

## Cases deliberately retained

The 20-name denied-environment matrix protects exact process-control/credential
names; the gateway delivery matrix covers different consumer env/kwargs contracts.
Neither was reduced. GCP source-build protocols 1/2/3, cancellation live/unknown
states, quota holds/global recovery, and the four terminal-processing combinations
remain: these cross real serialization, provider, state or database-error boundaries.

An attempted consolidation of `test_an_exhausted_job_fails_instead_of_looping`
into the expired-lease cleanup test was rejected after focused and isolated failures.
The direct `store.reclaim_expired` path records “giving up”, while `JobService.tick`
first terminalizes exhausted launch cleanup with “launch failed”. The existing
store test was restored unchanged; neither expectation was weakened. This is why
similar names and shared setup alone were not sufficient deletion evidence.

## Validation

Focused validation covers all three edited files, with root pytest configuration,
two xdist workers and dedicated database `ge_test_audit_worker_reduction`.
Final result: **449 passed in 34.98 seconds**. `ruff check` and `ruff format --check`
passed for all three edited files; `git diff --check` is clean. No full gate,
commit, push, or hosted CI rerun was performed by this lane.

Evidence: `/tmp/ge-test-audit/core-worker-reduction.log`,
`core-worker-reduction.xml`, baseline collection
`core-worker-reduction-before.txt`, and isolated rejected-consolidation output
`core-worker-reduction-isolated-red.log`. These timings describe this focused
local run, not a measured before/after speedup or a hosted CI guarantee.
