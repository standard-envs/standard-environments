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

## Delivery boundary

This revision installs withdrawal and the checked read. Worker registration
and publication follow separately. The worker must register dependencies
before taking the answer snapshot, retain watches on denial and serialize
publication under the same lock. It must discard an answer if the request
token, live scope or held header changed. The Run scores tab continues to use
REST until the worker and Zero delivery are in place.
