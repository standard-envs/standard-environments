---
type: adr
title: "ADR-0126: Withdraw public custom benchmark rounds at commit"
description: "Give the signed-in Run scores answer a separate grant and revoke it in pass 3 when its inputs change."
resource: "services/api/migrations/versions/20261230_public_benchmark_rounds.py"
tags: [adr, database, postgres, triggers, leaderboard, custom-benchmarks]
status: stable
timestamp: "2026-12-30"
sources:
  - "services/api/migrations/versions/20261230_public_benchmark_rounds.py"
  - "services/api/src/ge_api/db/tables/stored_rounds.py"
  - "services/api/src/ge_api/services/custom_benchmark_run_scores.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/tests/test_public_benchmark_rounds.py"
  - "services/api/src/ge_api/services/public_benchmark_round_inputs.py"
  - "services/api/src/ge_api/services/public_benchmark_rounds.py"
  - "services/api/src/ge_api/services/board_keys.py"
  - "services/api/tests/test_public_benchmark_round_worker.py"
  - "services/api/tests/test_ask_consumer.py"
  - "web/src/data/custom-benchmark-rounds-client.ts"
  - "web/src/data/custom-benchmark-rounds-zero.test.tsx"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/adrs/adr-0058-custom-benchmark-rounds-freshness.md"
  - "okf/architectures/analyze-board.md"
  - "okf/datasets/custom-benchmarks.md"
links:
  - "https://linear.app/standard-environments/issue/STA-870"
---

# ADR-0126: Withdraw public custom benchmark rounds at commit

A held ungraded trial can become owner-only while the benchmark stays public,
the scores stay the same and the group revision stands still. A grant to read
the benchmark cannot authorize that stored answer.

## Decision

Keep one complete, unfiltered answer per benchmark in `public_benchmark_rounds`.
Its presence grants the page to the audience named by `key`. Give each answer
a fresh `page_version`. Keep the authorized header generation, calculation time
and request sequence separate from the JSON response.

In a read-only repeatable snapshot, `public_rounds_answer` requires a public,
unarchived benchmark outside deletion. It uses a fresh contributor without
personal rights and the GET's `checked_stored_rounds` check. The trial, run,
task and freshness rules follow [ADR-0058](adr-0058-custom-benchmark-rounds-freshness.md).
A missing header, failed coverage, mismatched header identity, invalid row or
failure payload, or incomplete result leaves no answer. A complete empty page
has total zero and limit one. REST keeps its caller, window, group filter and
live fallback.

## Withdrawal

Revision `870a4f16be37` seeds requests for existing live public headers. Its
`_SOURCES` registry pairs each source projection with the endpoints to capture.
Statement triggers collect inserts including COPY, deletes including cascades,
and both sides of changed projections on updates. The transaction deduplicates
these endpoints in `public_benchmark_round_pending` and starts the existing
revision marker even for changes that leave the counter untouched.

Header, child, benchmark, membership, run group and board changes can name a
benchmark directly. The reverse index on `public_benchmark_round_watches`
also finds dependent benchmarks by kind and source ID. Watch the owner's
account and identities, related benchmarks, tasks and families, board marks,
groups, slots, jobs and trials. Include absent inputs and both membership
arms so a new execution, grade or permission can change a denied answer.
A truncate loses the old IDs, so it targets the benchmarks known through
grants, requests or watches.

After the revision upsert in [pass 3](adr-0054-deferred-settlement-lock-order.md),
pending work takes transaction advisory lock `(870, 1)`. The following READ
COMMITTED statement matches targets, deletes their grants and replaces each
outstanding request in `public_benchmark_round_asks` with a fresh sequence,
including when the grant was already absent. The four tables have no foreign
keys to lock earlier sources. Request writes wake the page-key consumer at commit.

## Register before answering

The control worker drains each benchmark separately. For a live public
benchmark with a stored header, it lists dependencies in a read-only
repeatable snapshot. It watches the held tasks' families even when the
score queue is empty. A new queue entry can change the answer's flags
without changing the header.

If any dependency lacks a watch, the worker adds the missing watches,
keeps the existing ones and advances `request_seq`. That update wakes a
fresh pass. A change that committed before the first watch becomes visible
in the new snapshot. Once the watches cover the inputs, the worker calls
`public_rounds_answer` in the same snapshot that listed those inputs.

## Publish under the withdrawal lock

For registration and publication, a short READ COMMITTED transaction takes
ACCESS SHARE on `custom_benchmarks` and `stored_benchmark_rounds` before
advisory lock `(870, 1)`, so a truncate can finish pass 3. A separate
statement after the wait checks the request sequence, live scope, header
generation and computation time. A missing or replaced request ends the
pass for that benchmark. A scope or header mismatch on the same request
leaves it for retry.

The worker commits the grant or withdrawal, retires obsolete watches and
acknowledges the matching sequence together. A denied answer on a live
public benchmark with a header keeps its inputs watched for recovery.
If the benchmark closes or the header disappears, the worker removes
its watches. Benchmark and header changes request a new pass directly.

## Delivery

Publish `benchmark_id`, `key`, `page_version` and `answer` together.
The authenticated `customBenchmarks.rounds` query selects one benchmark
and checks its key against the viewer's stored keys. The Run scores tab
accepts a complete empty answer. A withdrawal hands the tab back to the
[checked REST read](../architectures/zero-display-sync.md#custom-benchmark-run-scores).
