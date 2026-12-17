---
type: adr
title: "ADR-0061: One stored Analyze answer for a public benchmark"
description: "Store a signed-in grant and common status for each readable public custom board. Withdraw the grant at commit and publish replacement answers from durable requests."
resource: "services/api/src/ge_api/services/board_keys.py"
tags: [adr, database, postgres, triggers, locking, analyze, zero]
status: stable
timestamp: "2026-12-17"
sources:
  - "services/api/src/ge_api/services/board_keys.py"
  - "services/api/src/ge_api/services/public_analyze_inputs.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/db/tables/analyze_stats.py"
  - "services/api/migrations/versions/20261217_public_analyze_status.py"
  - "services/api/tests/test_public_analyze_boards.py"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/live-events.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1034"
---

# ADR-0061: One stored Analyze answer for a public benchmark

[STA-1034](https://linear.app/standard-environments/issue/STA-1034) makes the public
benchmark's Analyze board common to signed-in readers. The document already exists
in parts. A reader outside the owner's account can still pay for coverage, grades
and report visibility twice, on the status and document requests. Compute the common
answer when its inputs change and let every signed-in reader use that same answer.

## Decision

Keep one row in `public_analyze_boards` per eligible main board. Use
`audience:signed_in` and the existing parts. A Model setup stands alone. A Standard
partition grants its judge only with that partition. Store the exact ids and
calculation times of both documents, the selection and default, and the shared
status. Keep one separate row in `public_analyze_states` (`board_id`, `key`,
selection columns, `is_default`, `waiting`) for each live public board that gets
no grant, with no relation to parts: `waiting=true` when an unbuilt partition
falls back to another marked partition (`pending=true`), and `waiting=false` on
`AnalyzeStatsUnavailable`, a non-pending partition mismatch, or a task alias.
Keep the private input list and the queue out of Zero.

The worker uses the existing contributor stand-in with a new identity and no
personal rights. It checks a live publication, a current saved group or setup,
every covered trial and run in the pair, and whether any task would need an alias.
A failure leaves no shared grant. The same stand-in supplies the score flags,
build state, run progress, regrades, judging and invented-claim counts. An owner's
private assessments cannot change the common counts. The existing account keys,
dataset rules and REST refusals remain in force.

## Why a separate table and lock

Two local PostgreSQL 18.7 experiments on the 24-family fixture ruled out extending
the existing key diff. With the draft grant in `analyze_board_keys`, an older
worker at 4cc422aaa reconciled one shared Model key down to zero. In a second
experiment an unpublish plus explicit deletion matched zero rows while a key
insert was uncommitted. The late commit left one shared key on a private benchmark.
An absent row cannot be locked by deleting it.

Revision `1034ad5e001a` adds the independent grant and request tables without
foreign keys. Source statements capture affected ids from the old and new rows.
[ADR-0054](adr-0054-deferred-settlement-lock-order.md) orders the withdrawal after
campaign viewers. Pass five takes transaction advisory lock `(1034, 1)` and then
matches those ids against registered dependencies and current board ownership in
a fresh READ COMMITTED statement. It withdraws affected grants on access or
document changes and upserts one request per board with a new generation.
A score or assessment update can leave the last answer in place until replacement.

The worker reads requests and computes answers in a read-only repeatable-read
snapshot. On discovering a new dependency, it first registers the union with
the old set and updates the request. The resulting wake takes a new snapshot
that includes changes committed before registration. Even a refused board of
a live publication keeps its dependencies so it can regain access.

A short READ COMMITTED transaction takes the same lock and checks request
generations and document versions. It writes changed answers, removes obsolete
ones, upserts non-grant rows in `public_analyze_states` (deleting them when a
grant is written or the board stops being live), and acknowledges the
generations it served. Pass five leaves `public_analyze_states` alone and
withdraws only grants. A concurrent source commit either invalidates the
worker's snapshot or sees its grant and can withdraw it. A second consumer
cannot republish an acknowledged generation. Neither path takes source row locks
after the advisory lock.

## Rollout and costs

Ship the writer migration separately. It seeds requests for existing public main
boards. Earlier workers leave the new rows alone. This release changes no Zero
publication or visitor read. The subsequent delivery change must use the same
grant for selection and parts, including the paired judge, and invalidate
retained data on withdrawal. Replication takes time and cannot recall bytes.

The lock serializes even unrelated changes. On isolated PG 18.7, with 835 and 52
registered ids plus 12,000 synthetic ids, the array overlap scan for 500 unrelated
changes filtered three rows in 14.569 ms. Joining unnested ids to the events used
a hash join over 12,887 ids in 3.501 ms. With eight simultaneous writers the
median locked interval fell from 22.338 to 2.220 ms. An indexed relation held
the lock for 1.007 ms but initial registration took a median 39.243 ms against
11.488 ms for the array. The chosen join still reads every registered id.
These measurements describe the local fixture. Production scale remains unmeasured.
