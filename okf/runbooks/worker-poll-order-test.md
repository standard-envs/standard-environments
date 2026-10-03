---
type: runbook
title: "Worker rollback regression fixture"
description: "Keep the rollback regression's first and second polls deterministic."
resource: "services/worker/tests/test_durability.py"
tags: [runbook, testing, worker-queue]
timestamp: "2026-10-03T01:30:00Z"
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-03T01:30:00Z"
  method: "PR 638 (2026-10-02): read ge_worker.testing.launch_next and store.claim; launch_next now forwards an optional job_ids filter to store.claim, used by test_live_acceptance; added the section saying so."
  details: "Earlier: Store nothing, layer 5 (SN-U11, 2026-10-02): test_durability.py replaced the batch-tree discard tests with test_a_finished_job_has_no_runner_output_for_the_worker_to_discard and added test_ingest_reads_tasks_from_the_store_and_a_local_root_only_locally; the rollback poll-order fixture this note documents is unchanged. Attestation only. Earlier: Store nothing, layer 4 (SN-U10, 2026-10-02): test_durability.py gained test_a_remote_lanes_async_handle_and_cleanup_are_awaited; the rollback poll-order fixture this note documents is unchanged. Attestation only. Earlier: Original regression passed alone on fresh ge_test_workos_poll_order_20261001. Forced inverse timestamps reproduced its order assertion failure; intended distinct timestamps passed all 167 durability tests. Read against ge_worker.testing.bind_all and the regression fixture."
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
