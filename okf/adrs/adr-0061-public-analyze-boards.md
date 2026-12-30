---
type: adr
title: "ADR-0061: One stored Analyze answer for a public benchmark"
description: "Store a signed-in grant and common status for each readable public custom board. Withdraw the grant at commit and publish replacement answers from durable requests."
resource: "services/api/src/ge_api/services/board_keys.py"
tags: [adr, database, postgres, triggers, locking, analyze, zero]
status: stable
timestamp: "2026-12-22"
sources:
  - "services/api/src/ge_api/services/board_keys.py"
  - "services/api/src/ge_api/services/public_analyze_inputs.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/db/tables/analyze_stats.py"
  - "services/api/migrations/versions/20261217_public_analyze_status.py"
  - "services/api/migrations/versions/20261221_public_analyze_stale_states.py"
  - "services/api/migrations/versions/20261224_public_analyze_rebuild_waits.py"
  - "services/api/migrations/versions/20261230_authorized_analyze_board_grants.py"
  - "services/api/tests/test_public_analyze_boards.py"
  - "services/api/tests/test_public_analyze_read.py"
  - "services/zero/src/queries.ts"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/components/analyze-board/analyze-board.tsx"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/adrs/adr-0125-authorized-analyze-board-grants.md"
  - "okf/adrs/adr-0089-analyze-first-view-parts.md"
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
partition grants its judge only with that partition, and since STA-1296 (2026-12-22)
is granted without it when the judge covers a trial or run a signed-in reader may not
see. Store the exact ids and
calculation times of both documents, the selection and default, and the shared
status. Keep one separate row in `public_analyze_states` (`board_id`, `key`,
selection columns, `is_default`, `waiting`) for each live public board that gets
no grant, with no relation to parts: `waiting=true` when an unbuilt partition
falls back to another marked partition (`pending=true`) while the board still holds a
grant or a waiting row, and `waiting=false` when it holds neither, on
`AnalyzeStatsUnavailable`, a non-pending partition mismatch, or a task alias.
Since STA-1039 (2026-12-21), `public_history` exempts a covered task from aliasing
when it has no `case_key`, neither version has an unapproved generated origin,
and the live published benchmark holds a later version of its `org/name` at the pinned digest.
A board whose only aliases were such tasks is granted.
For custom benchmarks, the REST leaderboard uses this same predicate from
`visibility.py` for stored Standard pages, missing partition checks, group summaries
and Model groups (STA-1292). Since STA-881 (2026-12-30) the `bench:open` key of a
stored Standard or Model page uses it too, so Zero serves such a page to the readers
REST serves. A page's other keys, Run scores and dataset pages keep their own task checks.
Keep the private input list and the queue out of Zero.

The worker uses the existing contributor stand-in with a new identity and no
personal rights. It checks a live publication, a current saved group or setup,
every covered trial and run in the pair, and whether any task would need an alias.
A pair refused for a trial or run is checked again as the main board alone, and
passing grants that board with null judge ids. Any other failure leaves no shared
grant. The same stand-in supplies the score flags,
build state, run progress, regrades, judging and invented-claim counts. An owner's
private assessments cannot change the common counts. The existing account keys,
dataset rules and REST refusals remain in force. Non-public and public-proof-failed
custom benchmark boards extend this pass-five pipeline with per-audience rows in
`analyze_board_grants` and `analyze_board_states` and deliver them over Zero, REST,
and web (`analyzeBoards.grant*`, `useZeroAnalyzeGrant`) in
[ADR-0125](adr-0125-authorized-analyze-board-grants.md).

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
document changes and upserts one request per board with a new generation and, for those
two kinds and for a request that was not there, a new `access` (below).
A score or assessment update can leave the last answer in place until replacement.

Revision `5b0e71c4da92` sorts what a change does to the answer, so a rebuild no longer
looks like a loss of access:

| Change | Grant | Outcome left in that commit |
|---|---|---|
| The rows of a public regrade, or of a public re-run in a run group: its job saved or moving status, its trial, its rewards, its run-group execution | stays | none |
| A rebuild: any write to the three `analyze_*_stats` tables or a stored part other than the mark | deleted | `waiting=true`, copied from the grant |
| Any other captured change, with or without a rebuild in the same commit | deleted | none; a `waiting=true` row is deleted too |

A regrade's job names `retry_of_trial_id`; a re-run's holds a run-group execution with
`attempt_number > 0`. Either is public while its job is not purged or owner-only and none
of its trials is owner-only. A private one withdraws at once, because one private job
makes its whole run owner-only. The board does not watch a job it has just kept its charts
for, so a later change that makes that job private, purges it or gives it an owner-only
trial withdraws through the regraded trial and the run group. A status step may change
only `status`, `submitted_at`, `retained_output_ref` and `source_evidence_digest`; any
other field withdraws. A new source withdraws unless it is written as a regrade, a re-run
or a rebuild, and `test_every_captured_table_is_sorted_and_an_unlisted_one_hides` fails
until it is listed.
Rebuild ids go to their own private table, `public_analyze_rebuilds`, because a new
column on `public_analyze_pending` would have waited for every open writer. The grant
cannot stay through a rebuild: it carries the board's live parts, and new ones may cover
a run not every reader may see.

The worker reads requests and computes answers in a read-only repeatable-read
snapshot. On discovering a new dependency, it first registers the union with
the old set and updates the request. The resulting wake takes a new snapshot
that includes changes committed before registration. Even a refused board of
a live publication keeps its dependencies so it can regain access. A board left waiting
also keeps the dependencies of its last answer, so losing access to a run that answer
covered still deletes the waiting row. The worker never starts a wait for a board that
holds neither a grant nor a waiting row, because a loss of access leaves neither and an
open page keeps its charts through a wait; such a board gets `waiting=false`.

New trials can still put an answer off for long. A pass that finds one stores nothing for that
board, and listing the dependencies took 9 to 15 s in production on 2026-12-24. Registering
them in a listing of its own before each pass was built and taken out again (STA-1542): it
doubled that listing, and with 5 s added to each listing the first answer came later.

One order a page cannot tell from a rebuild: access is lost, the worker stores a new
answer, a rebuild swaps that answer for a wait, and the page sees only where that ends. It
then keeps the charts it had drawn before the loss until the next answer. Two routes lead
there: one delivery brings all three to a connected page, or the page loses its connection
and all three happen before it reconnects. The order was reproduced on 2026-12-24 on a
scratch database, where the steps took 8.4 s back to back.

A short READ COMMITTED transaction takes the same lock and checks each request's
`access` and the document versions. Since revision `e7a2c94d1b06` (STA-1542) `access` is a
number per board in a private table of its own, `public_analyze_access`. Pass five moves it
with every withdrawal and every rebuild and leaves it only for a change recorded as neither,
so a source nobody has sorted moves it. It moves for each new request too, so an answer read
for a request since served and removed matches none. No real sequence was found that
needs that last move, because a board's covered runs stay registered while the board is
unchanged; it is there so that the rule does not depend on that list being complete. A
board with no row there has not moved since that revision, and its first number counts as
a move. An answer is stored while `access` has not moved, even when a newer change to
scores waits; before, any newer change threw it away, so a board whose scores kept
changing faster than a pass had no answer until they stopped. The request is removed only
when its generation is also the one read, and one that stays keeps every dependency it
had, because a slower worker may still hold an answer that relied on them.

`access` is not a column on the request, because adding one needs an exclusive lock on a table
each pass reads for as long as it calculates. Beside a 10 s read, 21 of 102 tries of 2 s got
that lock, and every release would have waited for it. Creating a table and replacing a function
lock no existing table. The table has no foreign key, which would lock the requests again. Its
rows stay: a deleted board leaves one small row that nothing reads, and its id is never made
again, because `StoredBoard.board_id` and `_keep_page` take a random `uuid4`. The function tells
a new request from a standing one with `RETURNING WITH (OLD AS ...)`, which needs Postgres 18.

One gap remains while that revision is released. A commit already inside the old function moves
no `access`. If it takes a run away and is still open when a new worker takes its snapshot, that
worker can store an answer that covers the run. The request stays, so the next pass takes the
answer down. The gap is as long as such a commit. The longest seen in production, from the end
of scoring to the end of the commit, was 94.8 s (2026-12-24), and the function is only its last
part. On a scratch database a whole score commit took up to 5.6 s.

A main board is current with its stored judge or
with none. The left-out judge's ids stay registered as inputs, so opening its run or
rebuilding it moves `access` and asks again. It writes changed answers, removes obsolete
ones, upserts non-grant rows in `public_analyze_states` (deleting them when a
grant is written or the board stops being live), and acknowledges the
generations it served. Pass five withdraws grants, and since revision
`1e2ab0933b2e` it deletes each target's denied `public_analyze_states` row in the commit
that asks again, so the next answer inserts the row even when it repeats the last
denial. Since `5b0e71c4da92` a `waiting=true` row stays through that ask unless access
changed. A concurrent source commit either invalidates the
worker's snapshot or sees its grant and can withdraw it. A second consumer
cannot republish an acknowledged generation. Neither path takes source row locks
after the advisory lock.

## Delivery

Since STA-1034-P2 both custom-benchmark REST reads answer a live public selection
from its grant under `audience:signed_in` before the per-viewer rule: the status read
returns the stored status, and the board read splices the stored status and both
boards' part texts. A status read that opts in with `include_pending=true` answers
`{"kind": "pending"}` when there is no grant and the board is owed an answer. A read
without the flag still gets a grant's stored status when one exists, but never a
pending answer, so an existing client keeps the response shapes it parses, not
necessarily the same values. Each predicate, with the code that checks it, is listed
once in `okf/architectures/analyze-board.md` (Stored public benchmark status).

STA-1034-P2Z publishes `public_analyze_boards` and `public_analyze_states` to Zero,
with no ask, `access`, input or marker table. `analyzeBoards.publicSelection` takes a selection
(a benchmark with a model setup, or a group with a named partition or, when none, its
`is_default` row), never a board id, and returns the grant row under one of the viewer's
keys with both boards' document parts and no evidence parts. Since STA-1392 (2026-12-22) it
leaves out the compact `["task_values", …]` parts too, which repeat the cells it already
carries ([ADR-0089](adr-0089-analyze-first-view-parts.md)). `analyzeBoards.publicView` and
`analyzeBoards.publicValues` open by the same selection, grant row and key, and return those
parts in two reads, with the compact parts in place of the cells. The page opens the first, and
the second when a card needs it; it opens `publicSelection` only for a board stored without
`first_view`.
`analyzeBoards.publicState` returns the same selection's non-grant row, whose only
outcome is `waiting`. The custom benchmark page marks its boards `shared` while the
benchmark is public and unarchived, and only a custom source opens either query. The
board's status then answers from one source, and the page shows and refetches only that
source's answer:

- a grant whose status parses draws its own parts with no status or board GET, and
  reads its board over REST only when its main or named judge parts hold no built
  document, or its later parts have not matched the board within 3 seconds;
- a `waiting` outcome asks nothing. A page that drew the board for the same viewer and
  selection, from a grant or not, keeps it and says scores are being recalculated; any
  other page shows the building view;
- before either query's deadline the page shows Loading;
- otherwise one status GET with `include_pending=true` answers. Its key holds both
  queries' answers, so each new answer asks once and no timer asks again.

A withdrawn grant with no `waiting` outcome hides the kept board and its held controls
until a status GET answers after the withdrawal, and so does losing that outcome while the
board waits; with no grant, that GET and any board read answer under
the viewer's own access. Each time the replica starts answering a selection, the
page's API reads of that board take a new key, so no answer cached before is drawn
again, and the first status GET after the replica stops answering (a dropped
connection) hides the kept board the same way.

## Rollout and costs

Ship the writer migration separately. It seeds requests for existing public main
boards. Earlier workers leave the new rows alone. The writer release changed no Zero
publication or visitor read, and STA-1034-P2 served the grant over REST only.
STA-1034-P2Z's Zero delivery (Delivery, above) reads the same grant for selection and
parts, the paired judge included, and drops retained data on withdrawal. The two
tables reach a running replica through the release: Migrate's publication converge,
then the replica's full resync (`infra/zero/README.md`, steps 2 and 4). Replication
takes time and cannot recall bytes.

The STA-1039 history rule shipped with no start pass and no seeded asks: a board denied
before it is granted only when it is next asked. `drain_public_asks` registers a board's
new input ids before it answers, member tasks included on Model setups' boards, so a
board registered earlier gains those watches only at that ask. Revision `7fccea373e13`
adds `case_key` to the `tasks` comparison, so a case-only change withdraws a grant at
commit. Before it, the family's new `score_refresh_queue` row asked again without
withdrawing, and the grant stayed until the next answer.

Revision `1e2ab0933b2e` asks once for each board denied before it: under lock
`(1034, 1)` it deletes every `waiting=false` row and upserts that board's ask with a
new generation. `waiting=true` rows stay, because their build asks again when it lands.
After either delete, until the worker's answer commits, an asked board without a grant
has no `public_analyze_states` row, unless a rebuild left it waiting; the delivery change
answers such a read as pending when it asks for that answer (Delivery, above).

A waiting row pass five leaves always has an ask from the same commit, and only the
worker's next outcome removes that ask. A rebuild that fails before it stores leaves the
grant alone. When preparing the answer fails, the worker tries again after 1 s, doubling
to 30 s, and again when it starts; a refusal stores `waiting=false`, which ends the wait.

The lock serializes even unrelated changes. An earlier 2026-12-17 local fixture
with 835 and 52 registered ids plus 12,000 synthetic ids preferred storing one
`uuid[]` array per board with a hash join over unnested ids (3.501 ms vs 14.569 ms
for unindexed array overlap, and 11.488 ms vs 39.243 ms for one-time initial
registration). On 2026-12-17, a read-only production count showed a single live
public benchmark already has 3 main boards (2,088, 3,107, and 16,044 ids: 21,239
total, 16,425 distinct), superseding the array choice before migration
`1034ad5e001a` shipped. Re-measuring on isolated PG 18.7 (`jit = off`) at 1x, 5x
and 10x production sizes showed the array hash join held lock `(1034, 1)` for a
20-sample median of 1.708 / 8.473 / 16.952 ms on 1 unrelated id (EXPLAIN
3.546 ms at 1x, 34.699 ms at 10x) and 1.981 / 9.526 / 18.976 ms on 500 unrelated
ids; a GIN index regressed 500-id commits 12x (23.254 / 116.188 / 232.425 ms)
because PostgreSQL chose a sequential scan with `ids && changed` on 3-30 rows.
Storing normalized `(source_id, board_id)` rows with `PRIMARY KEY (source_id,
board_id)` and `ix_public_analyze_inputs_board (board_id)` uses `Index Only Scan`
/ `Bitmap Index Scan` in `settle_public_analyze`, cutting 1-id unrelated commits
to 0.059 / 0.107 / 0.130 ms (EXPLAIN 0.018 ms at 1x, 0.025 ms at 10x), 500-id
commits to 0.600 / 1.085 / 1.224 ms, and incremental +1-id registration on a 16,044-id board from 3.084 ms (TOAST
array rewrite) to 0.020 ms (delta insert, 154x faster), at the cost of slower
one-time initial registration of a 16,044-id board under lock `(1034, 1)`
(35.499 ms with the table vs 3.165 ms with the array). Production write
contention under concurrency remains unmeasured.
