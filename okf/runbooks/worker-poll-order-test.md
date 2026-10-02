---
type: runbook
title: "Worker rollback regression fixture"
description: "Keep the rollback regression's first and second polls deterministic."
resource: "services/worker/tests/test_durability.py"
tags: [runbook, testing, worker-queue]
timestamp: "2026-10-01T23:45:05Z"
verified:
  by: "runner-preparation-boundaries"
  at: "2026-10-01T23:45:05Z"
  method: "PR599 conflict reconciliation: retained main's earlier-first timestamp and flush; read against the rollback regression and this runbook. The rollback and runner-preparation downgrade tests passed (2 passed, 230 deselected). Earlier: Original regression passed alone on fresh ge_test_workos_poll_order_20261001. Forced inverse timestamps reproduced its order assertion failure; intended distinct timestamps passed all 167 durability tests. Read against ge_worker.testing.bind_all and the regression fixture."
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
