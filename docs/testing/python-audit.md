# Brooks-Lint Review

**Mode:** Test Quality Review
**Scope:** Package and service Python tests at baseline `1e1d5d52a3801f0c57c8584350c98e0c393c64ff`; frontend harness rows are delegated in the inventory.
**Health Score:** 70/100 before remedies (six warnings; balanced deductions).
**Trend:** First run for this audit scope.

The demonstrated problems are unbounded failure cleanup, duplicate execution, and tests that rely on incidental runtime state; the retained security and persistence assertions remain necessary.

## Test Suite Map

```text
All package/service Python files under tests/: 284
Files defining test functions:                266
Test function definitions before changes:   4,663
Frontend-owned harness files:                  4 (9 test definitions)
Python audit-owned files:                    280 (4,654 test definitions)
Own test definitions deleted:                  7
Repeated collected cases consolidated:        31 (32 repetitions -> one forced race)
Pruning-only collected-case reduction:         38
```

These are AST definition counts, not parametrized pytest collection counts. The separately added Linux hang regression is outside the pruning reduction; the CSV current counts include it. The inventory includes support/capture modules and keeps the frontend harness disposition separate. It does not count CLI or Vitest tests. The controller's complete host baseline collected 6,379 cases across the repository, finishing with 6,348 passed, 28 failed and 3 skipped in 184.96 seconds; those figures are not a passing CI result.

[python-inventory.csv](python-inventory.csv) contains one row for every baseline file, its behavioral subject and representative scenarios, test inputs, production imports, assertion/expectation counts, resource signals, current definition count, disposition, and observed Linux setup/call/teardown costs. Timing columns aggregate baseline phase reports from four workers; they include failing tests and exclude runner setup. Unfinished cases and files with no observations are explicitly labeled. Every file received a structural screen; the seven deletion decisions and the concurrency replacement additionally received direct comparison of the complete scenario and surviving assertions. A `keep` disposition means there is no demonstrated safe deletion from that screen, not a claim that every test is optimal. No heuristic alone authorized a deletion.

## Findings

### Warning

**T6 Architecture Mismatch — failure cleanup can prevent the suite from ending**
Symptom: Both SQL concurrency tests in `services/api/tests/test_migrations.py` entered a `ThreadPoolExecutor` while holding a blocking transaction. An assertion or PID-observation timeout exited the executor before the outer `finally` could roll back that transaction; executor shutdown waited for SQL that could not finish. Separate Linux diagnosis also found a runner cancellation hang in a retained source-token test.
Source: *xUnit Test Patterns* — Slow Tests and Erratic Test; *How Google Tests Software* — suite portfolio economics.
Consequence: A failed test can consume the entire job timeout and hide its initial failure. Reducing test count cannot cure this failure mode.
Remedy: Release the SQL blocker in a `finally` inside the executor context and bound competing SQL to ten seconds. Keep the concurrency invariants. The Linux runner defect is handled in a separate production change and its regression test; see the controller's Linux diagnosis.

**T3 Test Duplication — collected tests call other collected tests**
Symptom: Six wrappers in `test_app_selection.py` called four functions from `test_app_selection_mutation.py`, without changing arguments, parametrization, setup, or assertions. Two underlying scenarios therefore ran three times. `test_local_runner.py` separately repeated the exact credential-layer Antigravity API-key refusal.
Source: *xUnit Test Patterns* — Lazy Test and Test Code Duplication.
Consequence: Repeated ASGI/database setup gives extra runtime and redundant failures without an independent observation.
Remedy: Delete the seven wrappers/duplicates, retaining each original behavioral test. The exact mapping appears in the deletion ledger below.

**T3 Test Duplication — probabilistic repetition substitutes for a forced race**
Symptom: `test_concurrent_publishers_cannot_append_the_same_steps_twice` ran 32 times with identical data; the parameter only changed the temporary directory name. Starting two threads did not establish that they contended before either read its cursor.
Source: *xUnit Test Patterns* — Erratic Test and Lazy Test; *The Art of Unit Testing* — isolation.
Consequence: More cases increase runtime while leaving the important interleaving to the scheduler.
Remedy: Keep one test that pauses the first real tailer while its publication lock is held, confirms the second thread encounters a real kernel lock using a nonblocking probe, then releases the first writer. Both completion cursors and the single persisted message remain asserted. All event waits and future reads are bounded; the release event is set before executor shutdown even on assertion failure.

**T2 Test Brittleness — assertions access expired asynchronous ORM objects**
Symptom: Seventeen baseline failures reproduced in isolation as `MissingGreenlet`. Worker rollback legitimately expired objects, but subsequent tests read attributes synchronously, including an attribute inside a failure-injection callback.
Source: *xUnit Test Patterns* — Erratic Test; *The Art of Unit Testing* — test isolation.
Consequence: Tests fail before checking cancellation counts, route cleanup, accounting replay, gate reuse, authoring lineage, or recovery fairness.
Remedy: Explicitly await persisted-object refresh before assertions and service re-entry. Capture the stable image-build target ID before rollback for its callback. Keep every existing expected outcome and predicate; do not disable expiration or alter production transaction handling.

**T2 Test Brittleness — directory enumeration accidentally defines the scenario**
Symptom: `test_candidate_is_inspected_before_previous_selection_is_closed` assumed the older log was enumerated first. On Linux the injected failure occurred on the newer file before the older descriptor was opened, so its expected close event did not exist.
Source: *xUnit Test Patterns* — Erratic Test and Mystery Guest.
Consequence: Filesystem ordering, rather than the descriptor-safety contract, decides whether CI passes.
Remedy: Order the test's real `scandir` entries deterministically and retain descriptor-relative traversal capability checks. The production traversal remains unchanged, and the original inspect-before-close assertion remains intact.

**T1 Test Obscurity — operator configuration and Docker reach local process tests**
Symptom: Running from the managed worktree read its operator `.env`; ordinary API fixtures failed with the legacy AWS image-map configuration, while the clean archived baseline did not. The restart worker also inherited its checkout working directory despite receiving explicit test settings. On Linux, the HTTP/live-stream acceptance fixture launched a plain Python Harbor stub that creates no containers, but cleanup still queried a real Docker daemon and refused terminalization when none was available.
Source: *xUnit Test Patterns* — Mystery Guest and General Fixture.
Consequence: Local credentials/configuration can change a test's dependencies or behavior and produce misleading failures.
Remedy: The controller isolates implicit dotenv settings in root fixtures while keeping explicit dotenv tests and opt-in live suites. The restart subprocess now runs from its temporary directory and uses supplied test settings. The process-only live acceptance test supplies an absent-provider seam restricted to its exact agent/verifier session IDs and verifies both were checked. Real runtime-state, evidence cleanup, HTTP, SSE, persisted status, and terminal trajectory assertions remain. `test_harbor_provider_liveness.py::test_r12_provider_blocked_cleanup_can_resume_before_exhaustion[live/unknown]` separately preserves the provider-liveness refusal/recovery contract.

## Deletion and replacement ledger

All app-selection survivors are in `services/api/tests/test_app_selection_mutation.py` and were already collected independently. No production behavior was removed.

| ID | Removed test in `services/api/tests/test_app_selection.py` | Surviving test | Evidence |
| --- | --- | --- | --- |
| PY-D1 | `test_selection_writes_declaration_and_component_binding` | `test_selection_appends_once_and_deselect_restores_base_bytes` | Wrapper directly awaited the survivor with the same `client`, `session`, `users`. |
| PY-D2 | `test_deselect_is_a_clean_inverse` | `test_selection_appends_once_and_deselect_restores_base_bytes` | Identical wrapper body to PY-D1; survivor asserts selection and byte-exact inverse. |
| PY-D3 | `test_generated_toml_includes_collect_and_healthcheck` | `test_generation_is_contract_derived_and_state_dumps_are_ordered` | Wrapper directly awaited the survivor with identical fixtures. |
| PY-D4 | `test_stateful_app_wires_its_state_dump` | `test_generation_is_contract_derived_and_state_dumps_are_ordered` | Identical wrapper body to PY-D3; state-dump assertions already execute in the survivor. |
| PY-D5 | `test_selection_produces_a_stable_build_spec_digest` | `test_selection_plan_is_pure_order_independent_and_refuses_collisions` | No inputs or assertions added; directly invoked the collected survivor. |
| PY-D6 | `test_app_slugs_stays_derived` | `test_app_slugs_stays_derived_from_the_selected_bundle` | Directly awaited the collected survivor with the same four fixtures. |

| ID | Removed/replaced case | Survivor | Evidence |
| --- | --- | --- | --- |
| PY-D7 | `packages/ge-core/tests/test_local_runner.py::test_agy_has_no_api_key_path_to_offer` | `packages/ge-core/tests/test_credential.py::test_antigravity_has_no_api_key_pair_and_says_why` | Both call `env_for(ANTIGRAVITY, API_KEY, "sk-nope")` and require the same `CredentialNotMaterialisable` exception/message. Deleted test never constructed a runner; its `tmp_path` was unused. |
| PY-R2 | `services/worker/tests/test_live_publisher.py::test_concurrent_publishers_cannot_append_the_same_steps_twice[0..31]` | Same unparameterized test name | Thirty-two identical scheduling attempts replaced by one forced contention, keeping the two cursor outcomes and exactly-one stored step. |

## Retention decisions and cost follow-ups

- Identical bodies with different security inputs are retained: shim state corruption versus missing open flags, and percent-encoded URLs versus unsafe URL shapes. Those inputs cover distinct failure modes.
- Same-call comparisons in manifest hashing, bundle hashing, endpoint aliasing, and seeded digest sampling are determinism checks, not literal tautologies. Keep them alongside key-order/content/seed perturbation cases.
- Schema constraints, private credentials, table registration, and model defaults can protect contracts even when short. No blanket deletion of model/schema or source-policy tests was made.
- Mocked cloud/provider calls are often the actual external boundary, with meaningful arguments, state changes, and failure results asserted. Mock count alone is not proof of coverage illusion.
- Existing sleeps of 30–60 seconds often describe child processes or cancellable fake work; they are not all elapsed test delays. The local baseline's slowest retained subprocess cancellation tests were about 5–6 seconds. Remove waits only when a deterministic event expresses the same interleaving.
- Shared database migrations already have session scope, and per-test rollback is materially different from rebuilding schema per test. Keep committed concurrency/migration tests isolated instead of merging their transactions into a shared fixture.
- Static resource signals are an investigation index, not a claim that network clients perform live I/O. Separate Linux duration columns contain measured phase-report totals, excluding unfinished calls. Required-suite runtime acceptance belongs to repeated hosted runs, including setup; passing local runtime alone does not establish it.

## Validation

- Isolated reproduction in a clean working directory: **17 failed in 10.82s**, each with the original `MissingGreenlet` failure.
- Focused repaired/surviving scenarios: **99 passed in 18.01s**. This includes all 17 failures, the whole live-publisher file, credential and app-selection survivors, both SQL concurrency tests, and the real worker restart test.
- Deterministic directory-order regression: **1 passed in 0.04s** on the host; Linux validation is recorded by the controller.
- Isolated Linux process-only live acceptance: unchanged test **1 failed in 4.82s** with provider-liveness cleanup blocked; same single-file test after the provider seam fix **1 passed in 3.62s** on a fresh sibling database. Logs: `linux-live-red.log` / `linux-live-green.log` in the controller evidence directory.
- Runtime mutation of the publication lock to a no-op: the replacement concurrency test fails with `publishers did not contend` in **3.00s**. No tracked production file was modified for this probe.
- Forced PID-observation failure in each SQL concurrency test: the original injected exception escapes in **0.05s** and **0.03s**, respectively, after cleanup. Neither executor hangs.
- Ruff formatting and checks pass for the edited Python tests. All test execution used `GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_audit_python`.

## Summary

Seven duplicate definitions and 31 repeated invocations are removed with explicit surviving coverage. The larger improvement comes from making failure, concurrency, and environment boundaries deterministic while preserving the tests that exposed real defects. Hosted ten-minute acceptance and the Linux runner repair are separate evidence tracked by the controller.

## Rebase reconciliation

Implementation was rebased onto `8c1bb1d1` (PR #308) after the audit baseline.
Upstream independently landed most of the same ORM fixture repairs; those fixes
appear once in the final tree. This branch retains the additional plain-job refresh
and stable image-build recovery-page ID capture. New upstream admission, build-failure
and redaction tests remain because they exercise distinct pending-digest states.
The inventory current-count column reflects the rebased tree; baseline runtime
columns retain their historical meaning.

## First hosted-run follow-up

The first hosted run after billing recovery exposed two worker failures on
`a8cae24c` that passed on macOS and the Linux ARM64 diagnostic machine.

- **PY-R4:** `test_aws_dispatch_does_not_inherit_local_or_gcp_caps[500]`
  exceeded the 60-second per-test limit. A local SQL probe counted **18,853
  statements, including 15,548 SELECTs**, for one case (7.30s call locally).
  The 1/10/500 repeated full lifecycles now become one real two-job concurrent
  dispatch with other-lane caps set to one, plus real-SQL selection tests at
  AWS limits one and 500 over 501 pending rows. Three collected cases remain.
  Their combined probe used 2,583 SQL statements including fixture migrations;
  the concurrent call took 0.22s and the 500-boundary call 0.04s. Inheriting the
  local cap and selecting 501 rows each fail the appropriate replacement test.
- **PY-R5:** cancellation commits durable Harbor terminal proof before completing
  cleanup. A second worker can claim the cancellation row during that handoff;
  the old implementation calls `runner.cancel` again. The existing concurrency
  test now forces both the held-row-lock boundary and the committed-proof
  boundary. It failed in 1.99s before a four-line production correction reused
  the retained terminal handle and existing terminalization path, then passed
  in 1.90s. Exactly-one cancellation and persisted CANCELLED state are asserted.
  This repairs production behavior; no expected cancellation count was relaxed.

The full durability and AWS files pass together: **164 tests in 23.45s**.
Hosted evidence remains required on the final revision.

### Oversized pytest case names

The next hosted API shard stopped logging immediately before OpenRouter's
oversized-response case. Its unlabelled `bytes` parameter contains 2,097,153
bytes; pytest embedded the entire payload in a **2,097,269-byte node ID**.
Collection of all 6,457 repository cases, including opt-in markers, found eight
node IDs over 256 bytes across five parametrizations. The next largest was
1,138 bytes, from the authoring path-length rejection test.

Explicit semantic IDs now label those five parametrizations: malformed
OpenRouter responses, API and core authoring path rejection, Docker image-name
normalization, and unsupported app-selection TOML. Payloads and assertions are
unchanged: AST comparison of each complete file, excluding only `ids` keywords,
is identical. All **6,457 cases remain collected**; total node ID bytes fall
from **2,790,706 to 690,891**, and the maximum falls to **256 bytes**.

The same 38 focused cases passed before and after the change. With `-vv`, their
captured output shrank from **2,105,442 to 5,627 bytes**, and the longest line
from **2,097,283 to 152 bytes**. Local execution took 2.20s before and 6.97s
after; this change establishes reduced log amplification, not faster test
execution. GitHub runner log processing is the suspected hosted stall boundary;
confirmation requires a subsequent hosted run. Ruff check and format pass for
all five files. Diagnostic artifacts are `nodeid-{before,after}.json` and
`nodeid-verbose-{before,after}.log` under `/tmp/ge-test-audit/`.

## Deeper API overlap review (after `5276f525`)

This pass inspected candidate overlaps and costly repeated setup in
`test_corpus_ingest.py`, `test_jobs_api.py`, `test_run_groups_api.py`, and
`test_dataset_admission.py`, against the production ingest, job-router,
retry-service, and admission-validator branches. These families contained
412 test definitions and 539 collected cases. The result is **400 definitions
and 515 collected cases: 12 fewer definitions and 24 fewer collected cases**.
This is assertion-preserving consolidation, not the removal of 24 distinct
behavioral scenarios. Current counts and dispositions are updated in the four
inventory rows; their frozen baseline counts and Linux baseline timings remain.

### PY-R6: repeated real corpus ingestion

Seven COMPLETE_JOB tests each ingested the same eight real trial documents;
one also ingested them again to check idempotence. The retained
`test_complete_corpus_job_preserves_evidence_and_reingests_without_duplicates`
now indexes the task identities once, ingests once, checks every former
read-only assertion, then reingests to check the four persisted table counts.
This reduces eight ingest calls to two. The production `ingest_job` delegates
to `ingest_job_result`; promoted columns, payload scrubbing, reward rows and
cost provenance derive from the same retained trial documents. Cost attribution
does not branch on whether the task link resolved. Unresolved-task ingestion
and late resolution remain separate tests.

| Former test in `test_corpus_ingest.py` | Retained observation |
| --- | --- |
| `test_harbor_payload_round_trips_the_document_after_security_scrubbing` | Complete-job survivor: all eight scrubbed trial documents and the job document, including legacy evidence authority |
| `test_promoted_columns_match_their_payload_source` | Complete-job survivor: exact IDs, lock digests, checksums, names, providers, verifier mode, token counts and costs |
| `test_trial_rewards_have_one_row_per_dimension_with_the_same_values` | Complete-job survivor: exactly 16 persisted dimensions and their values |
| `test_trials_resolve_to_the_tasks_they_ran` | Complete-job survivor: eight resolved task IDs checked against the real locks |
| `test_every_costed_trial_records_who_paid` | Complete-job survivor: exactly the costed trial IDs, UNKNOWN credential source and equal recorded cost |
| `test_backfilled_trials_are_not_eligible_for_delivery` | Complete-job survivor: Python delivery eligibility and SQL eligibility predicate both reject every backfilled cost row |
| `test_re_ingesting_the_same_job_adds_no_rows` | Complete-job survivor: second ingest reports zero new/eight existing trials; Job, Trial, TrialReward and CostAttribution counts stay fixed |
| `test_trial_resolves_to_its_task_through_the_lock_digest` | `test_job_and_trials_land_with_promoted_stats` now also asserts the persisted task ID after real dataset and synthetic job ingestion |
| `test_a_trial_with_only_a_lock_file_is_incomplete_and_mints_nothing` | `test_partial_corpus_job_distinguishes_incomplete_and_unreadable_without_rows`: exact three trial names, messages, absent IDs and zero persisted rows |
| `test_a_damaged_result_document_is_reported_as_unreadable_not_pending` | Same partial-job survivor: five distinct unreadable outcomes, exact diagnostic message and three incomplete outcomes |

The two PARTIAL_JOB tests inspected different categories from the identical
report and never modified it; those assertions now follow one ingest. Together
with the synthetic task-link consolidation, this removes eight repeated ingest
calls and eight fixture lifecycles. AST comparison confirms the complete-job
survivor contains every assertion predicate from all seven former tests.
Multi-dimensional synthetic rewards, conflicting/redacted dimensions, incomplete
trials becoming complete, late task resolution, digest drift, package reuse and
commit/resume boundaries remain independent.

### PY-R7: job HTTP tests with strict subset observations

| Removed test in `test_jobs_api.py` | Survivor and transferred assertion |
| --- | --- |
| `test_replaying_the_same_active_task_returns_the_existing_job` | `test_active_replay_is_idempotent_conflict_is_field_only_and_terminal_reruns`: same two POSTs; now asserts both HTTP 202 responses and exactly one JobSubmission before conflict/terminal rerun checks |
| `test_active_task_launches_are_never_deduplicated_across_principals` | `test_active_job_read_is_principal_scoped_and_terminal_jobs_clear`: same contributor/admin POSTs; now explicitly asserts their job IDs differ before principal-scoped reads |
| `test_a_stranger_cannot_read_someone_elses_job` | `test_job_reads_are_never_shared_across_dev_principals`: same owner-created job and stranger HTTP 404; now also checks admin HTTP 200 and its private cache headers |

`routers.jobs.get_job` applies the same submitter-or-admin predicate to the
former stranger test and the cache-boundary test. The survivor preserves both
sides of that predicate. Active POST replay still checks persisted cardinality;
concurrent replay uses independent sessions in its separate retained regression.
Cancellation signaling/worker completion, retry authorization and retained
outputs remain untouched, including the slow hosted cancellation test.

### PY-R8: share retry setup while retaining the full Cartesian behavior

`test_http_retry_reports_credential_refusal_and_recovers_same_binding` previously
created a benchmark, run group, failed job and expired credential sixteen times
for budget × stage × principal × reason-selection combinations. It now retains
four collected **budget × stage** cases, each exercising both principals and
both explicit/inferred reason selection: **all sixteen HTTP scenarios remain**.
The same expired-credential refusal, secret-label non-disclosure, zero-row
refusal, exact recovered credential binding, stage-specific regrade/full-run
configuration, and idempotent HTTP replay assertions execute in every combination.

The production service checks principal ownership/admin rights and explicit or
inferred reasons before dispatching the same candidate to credential resolution.
Sharing the pre-request state therefore avoids twelve equivalent benchmark and
automatic-retry setups. Each HTTP scenario runs inside its own PostgreSQL
savepoint, rolled back in `finally`. After every scenario the test compares job
IDs/statuses, credential IDs/expiration, current execution authority and operator
request count to the original state. The comparisons are unordered. Failures
include the principal and reason-selection values in an exception note. An AST
assertion comparison found no removed original assertion predicates.

This does not narrow the matrix to selected pairs. Distinct budget/stage setup,
revoked-agent regrade behavior, same-key recovery, inferred-reason replay, admin
access and original-credential retention all remain exercised together.

### PY-R9: a receipt fixture rewritten to its existing value

`test_source_inventory_declares_explicit_member_identity_fields` assigned
`["task_id"]` to `_receipt()`'s existing `["task_id"]`, then validated the same
receipt as `test_receipt_accepts_every_approved_section_and_is_closed`. Its only
production observation—the parsed `("task_id",)` tuple—now lives in that
survivor. Fixture-only `isinstance` checks and redundant parsing disappear.

Other admission cases remain: field-specific schema rejection, distinct
row/column/size limits, literal-path traversal, descriptor races, manifest
coverage, metadata evidence and independent stage findings reach different
validation guards. The full admission family is inexpensive locally (about
0.6s aggregate case time); no broad matrix truncation was justified. Likewise,
the maximum atomic retry source slice and AWS lane ceiling tests retain their
actual cardinality boundaries rather than being reduced to small examples.

### Validation and cost evidence

Using the isolated `ge_test_audit_api_reduction` database, the four original
files passed **539 tests in 65.82s**. The first consolidated revision passed
**516 tests in 65.52s**. The final receipt consolidation removes one further
case; after that change and read-query/isolation comparison cleanup, all six
impacted final cases passed in **7.57s**. Final collection contains 515 cases.
Ruff check/format and `git diff --check` pass. No production behavior changed.

JUnit aggregate case times (including fixture phases) were:

| Family | Before | Consolidated comparison |
| --- | ---: | ---: |
| Corpus ingest | 14.724s | 12.584s |
| Jobs API | 17.147s | 16.546s |
| Run groups API | 32.192s | 29.298s |
| Credential recovery matrix alone | 3.950s | 1.194s |

Overall elapsed time barely changed in this one comparison; these data establish
less repeated setup and lower measured case time, not a reliable whole-suite
speedup or a hosted-CI timing guarantee. Evidence files under
`/tmp/ge-test-audit/` are `api-reduction-{before,after}.{log,xml}`,
`api-reduction-final-focused.log`, and `api-reduction-final-collection.log`.
