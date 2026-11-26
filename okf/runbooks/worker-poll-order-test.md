---
type: runbook
title: "Worker rollback regression fixture"
description: "Keep the rollback regression's first and second polls deterministic."
resource: "services/worker/tests/test_durability.py"
tags: [runbook, testing, worker-queue]
timestamp: "2026-10-03T01:30:00Z"
verified:
  - by: "claude/test-session-autoflush"
    at: "2026-10-12T01:33:52Z"
    details: "Dependency only (test session autoflush, 2026-10-12): test_durability.py gained one flush after the test's own edits in test_gcp_preparation_pause_is_committed_in_the_job_handle. The two tests this runbook describes are not changed and no sentence here is."
    method: "Dependency-only: Read the runbook's whole body (29 lines) against the diff of test_durability.py, which touches neither test_a_rollback_inside_one_poll_does_not_break_the_rest_of_the_tick nor test_capacity_lock_is_released_before_runner_submit. Not read against the worker code."
    status: unknown
  - by: "claude/worker-timing-flakes"
    at: "2026-10-05T13:05:51Z"
    method: "Worker timing flakes (2026-10-05): read the new closing paragraph against test_capacity_lock_is_released_before_runner_submit in test_durability and the commit-before-launch comment in JobService.admit (ge_worker/service.py). Poll-order instructions are unchanged; no fresh whole-note attestation is claimed. Earlier: Read the new paragraph against FakeRunner preparation methods in test_durability and select_runner_policy, _select_synthetic_policies, _mark_prepared and synthetic_preparation_identity in ge_worker.testing. The SQL fixture uses each job’s actual deployment and environment. Poll-order instructions are unchanged; no fresh whole-note attestation is claimed. Earlier: PR 638 (2026-10-02): read ge_worker.testing.launch_next and store.claim; launch_next now forwards an optional job_ids filter to store.claim, used by test_live_acceptance; added the section saying so."
    details: "Worker timing flakes (2026-10-05): the capacity-lock test waits on the runner started event with 60s hang guards instead of a 5s bound and a 1.2s sleep. Scope is the new closing paragraph. Earlier: Synthetic runner policy (2026-10-03): the VM test driver records a selected policy and composite completion before driving admission; rollback timestamps remain explicit. Scope is the new fixture paragraph. Earlier: Earlier: Store nothing, layer 5 (SN-U11, 2026-10-02): test_durability.py replaced the batch-tree discard tests with test_a_finished_job_has_no_runner_output_for_the_worker_to_discard and added test_ingest_reads_tasks_from_the_store_and_a_local_root_only_locally; the rollback poll-order fixture this note documents is unchanged. Attestation only. Earlier: Store nothing, layer 4 (SN-U10, 2026-10-02): test_durability.py gained test_a_remote_lanes_async_handle_and_cleanup_are_awaited; the rollback poll-order fixture this note documents is unchanged. Attestation only. Earlier: Original regression passed alone on fresh ge_test_workos_poll_order_20261001. Forced inverse timestamps reproduced its order assertion failure; intended distinct timestamps passed all 167 durability tests. Read against ge_worker.testing.bind_all and the regression fixture."
    status: pass
sources:
  - resource: "services/worker/tests/test_durability.py"
  - resource: "services/worker/src/ge_worker/testing.py"
related:
  - "okf/runbooks/worker-loop.md"
---

The durability regression
`test_a_rollback_inside_one_poll_does_not_break_the_rest_of_the_tick` must poll
the rollback job first, then prove that the next job still gets polled.
Both submissions happen in one SQL transaction and can receive the same
transaction-clock timestamp. The test driver orders active jobs by
`submitted_at`; a tie does not establish which job runs first.

The fixture sets the first launched job's timestamp one second before the
second job's timestamp and flushes before driving the polls. The existing
order assertion remains intact. Worker behavior and production ordering are
unchanged.

This flake stopped a local WorkOS setup push gate after the other 9,952 Python
tests passed. On a fresh owned database the original test passed alone;
forcing the inverse timestamp order made it fail deterministically. The
intended fixture order then passed the complete durability test file.

The same test driver module, `ge_worker.testing`, lets `launch_next` take a
`job_ids` filter (2026-10-02). It only narrows which waiting row a test claims and
does not change the poll order this fixture pins.

Synthetic VM fixtures now record a selected runner policy for the job’s deployment/environment and a matching composite preparation marker before driving admission. `FakeRunner` supplies the preparation capability and exact digest. Missing-policy and legacy-proof regressions create their own incomplete rows, so the ready-fixture helpers do not replace those cases. The rollback regression still supplies distinct timestamps and retains its poll-order assertion. Real phase-boundary tests separately cover preparation holds and permanent errors.

A gcpbatch row's `external_ref` in a worker test is the JSON of a typed
`GcpBatchHandle`, as production writes it. `ge_worker.testing.batch_handle_json`
builds one. `launch_ref` returns it for a gcpbatch job and the plain `"4242"` for a
docker or local one; `FakeRunner.submit` in `test_durability.py` and
`test_job_submission.py` uses it. A test that moves a launched job onto the gcpbatch
lane calls `move_to_lane`, which sets the lane and, for gcpbatch, the typed ref. The
skill2env `ConversionRunner` returns its `ConversionHandle` journal as the ref, as its
production runner does. `services/worker/tests/conftest.py` refuses, when the ORM
inserts or updates one, a gcpbatch `JobSubmission` whose ref the production reader for
its kind cannot decode (`_parse_handle` for ordinary kinds, `ConversionHandle` for
`skill2env_generate`; a new creation kind needs a reader added there), and
`test_gcpbatch_ref_guard.py` pins that. A bulk `sa.update` is not checked, because it
can set a ref without naming the row's lane. The guard is armed only while a worker
test runs. A test that must store an undecodable ref past the flush carries
`@pytest.mark.corrupt_gcpbatch_ref`, which turns the guard off for that test; a test
that expects the guard's refusal never does. Two tests carry it:
`test_batch_sweep.py`'s unparseable-handle test, and the guard's own test that a
disarmed guard stores a bad ref as written.

`test_capacity_lock_is_released_before_runner_submit` in the same file waits on
the blocking runner's `started` event, never on elapsed time. Admission commits
both slot claims before any launch starts, so once `started` fires a second
`admit()` that returns proves the capacity lock is free. The 60 second bounds
are hang guards: a regression blocks on the lock rather than running slowly.

`test_slow_launch_cancellation_is_attempted_only_once_in_the_tick` also ends
each wait on an event. It races the runner's `started` event against the tick
itself. If the tick ends first or `HANG_GUARD_S` runs out,
`assert started.done()` fails with "runner.submit was not reached", unless the
tick ended with an exception: the `finally` block awaits the tick and raises
that exception in the assertion's place. The cancelling session then
selects the job row with `FOR UPDATE NOWAIT`. The worker holds no row lock
across `runner.submit`, so the select answers at once, and a lock held there
fails the test with `LockNotAvailableError` on `job_submissions`. After
`release.set()` the test awaits the tick under `HANG_GUARD_S` again. Both 60
second bounds are hang guards: a slow worker fails this test only after 60
seconds. The worker code is unchanged.
