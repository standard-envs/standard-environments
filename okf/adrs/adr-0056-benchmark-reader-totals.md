---
type: adr
title: "ADR-0056: One stored benchmark answer for ordinary readers, replaced by whole families"
description: "A custom benchmark's ordinary readers share one answer built with no account from the benchmark's grant or publication context; each task family where it differs from the owner's stored rows is replaced whole, with no rows when the readers hold none. The owner keeps its own build and the campaign comparison stays publication-only."
resource: "services/api/src/ge_api/services/benchmark_reader_totals.py"
tags: [adr, leaderboard, custom-benchmarks, permissions]
status: stable
timestamp: "2026-12-16"
sources:
  - "services/api/src/ge_api/services/benchmark_reader_totals.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "services/api/src/ge_api/services/leaderboard_totals.py"
  - "services/api/src/ge_api/db/tables/leaderboard_totals.py"
  - "services/api/migrations/versions/20261216_leaderboard_totals_audiences.py"
  - "services/api/src/ge_api/services/benchmark_deletion.py"
  - "services/api/src/ge_api/services/benchmark_access.py"
  - "services/api/src/ge_api/services/task_access.py"
  - "services/api/tests/test_benchmark_reader_totals.py"
related:
  - "okf/architectures/analyze-board.md"
  - "okf/adrs/adr-0049-leaderboard-first-read.md"
links:
  - "https://linear.app/standard-environments/issue/STA-878"
  - "https://linear.app/standard-environments/issue/STA-363"
---

# ADR-0056: One stored benchmark answer for ordinary readers, replaced by whole families

A custom benchmark's stored pages and leaderboard totals are built as its owner sees them. Any
other reader reads live, logged `leaderboard_live_read reason=viewer`, because their evidence
can be narrower than the owner's ([analyze board](../architectures/analyze-board.md)).
[STA-363](https://linear.app/standard-environments/issue/STA-363) asks for stored answers for
those readers, and [STA-878](https://linear.app/standard-environments/issue/STA-878) is its
first step. The team's RES-LEADERBOARD research verdict (2026-12-16) set the design; this
record holds the parts later PRs build on.

## Decision

1. **The owner keeps its own build.** Its totals rows stay `creator = ''` and its pages stay
   as they are. For a live published benchmark, STA-1036..1039 switches `private_group_scope`
   (which `owner_scope` uses) to the signed-in stranger's scope (`shared_group(None)` plus
   anchored non-direct trial lineage checks), so `creator = ''` and `audience:ordinary` match
   on live published benchmarks while private shared benchmarks keep their separate owner build.
2. **Ordinary readers share one answer, built with no account.** An ordinary reader holds a
   current grant to the benchmark or, for a published benchmark, is any signed-in account.
   `leaderboard_groups.reader_group_scope` passes the benchmark to
   `shared_group(None, group, benchmark_id=B)` at every group join and to
   `task_access.visible_to(None, benchmark_id=B)` for newer task versions, and keeps
   `trial_evidence_allowed(None)`. It therefore reads the benchmark's committed groups: no
   owner-only credentials, no draft revision, and no generated task whose security review
   has not passed. Of newer task versions it reads those that are public or, on an
   unpublished benchmark, its own members with an approved origin. Building this answer
   grants no access. A read still needs the reader's own current grant or publication. The
   campaign comparison keeps `shared_group_scope`, which opens a published benchmark's
   groups only.
3. **A differing family is replaced whole.** The readers' totals are compared with the
   owner's stored rows per task family (`task_key`), over the families a caller names and
   every family either side holds (`benchmark_reader_totals.family_replacement`). Every
   column except `owner_kind`, `owner_id`, `creator` and `writer_version` is compared with
   each value's type: pool, configuration, judges, roots, executions, slot tasks, scores,
   times, order and multiplicity. A family that differs in any row, in either direction, is
   replaced whole. All the owner's rows for that key are left out and the readers' rows are
   used instead, which is no rows when the readers hold none. An equal family keeps the
   owner's rows. A tie that keeps another root differs even when the totals agree.
4. **The comparison base is the owner's stored rows**, the rows a fold reads, so an equal
   family reuses exactly what it was compared with. `reader_replacement` runs after the
   owner's families are rewritten, in the same transaction.
5. **The readers' rows are labelled `creator = 'audience:ordinary'`** under
   `owner_kind = 'benchmark'` (`ORDINARY_AUDIENCE`). A creator's user id is stored only under
   `owner_kind = 'dataset'`, so the label cannot collide with one, and it grants no access. A benchmark fold will not use the dataset creator rule in
   `folded_evidence`, which keeps the base family whenever no replacement row exists.
6. **Delivery order.** STA-878a builds and compares, and stores nothing. STA-878b stores the
   replacements with a manifest per benchmark and audience (decisions 7 and 8), so an empty
   replacement and a missing one differ. STA-878c routes the remaining changes that make them
   stale, such as pending score rows and asks. STA-879 to STA-882 serve them on GETs and Zero
   and add personal answers. STA-363 closes when no custom benchmark GET scores live.
7. **Stored with a manifest, covered only on the owner's current generation (STA-878b).**
   `leaderboard_totals_audiences` has one row per benchmark and audience. Audience `''` holds
   the owner's generation. Statement triggers on `leaderboard_task_totals` add 1 to it for each
   INSERT, UPDATE or DELETE that touches the benchmark's `creator = ''` rows, so an older pod's
   or a rollback's owner write counts too, and a TRUNCATE deletes every audience row. The
   `audience:ordinary` row is the manifest: its own generation, the owner generation it was
   built on, the families compared, the replaced keys with their row counts, and its writer
   version (`READER_WRITER_VERSION`, 1). `covered` holds only when all of these are true: the
   manifest is at that writer version or newer; it was built on the owner's current generation
   (a missing owner row counts as 0); no owner row is below `WRITER_VERSION`; and each replaced
   key's nonzero row count matches its stored reader rows. The drain's `store_task_totals`
   reads each benchmark holder's state before its owner rows move, then writes the readers
   after them. The write is whole when the owner was rewritten whole, or when the readers were
   uncovered and the owner was rewritten. It covers only the drain's families when the readers
   were covered. A holder that was neither covered nor rewritten is left to the start pass.
   Deleting a benchmark deletes its audience rows right after its totals, in the deletion
   transaction and again in the post-commit re-drop.
8. **A failed reader write is recovered, not lost.** Each benchmark's reader write runs in its
   own savepoint. A failure rolls back that benchmark's reader rows and manifest, logs
   `leaderboard reader totals failed benchmark=<id> type=<exception> error=<message>`, and lets
   the drain's owner writes commit. A lock-order error is not caught. The drain then stamps
   that manifest on generation -1, which no owner generation equals, so the readers read as
   uncovered even when their owner was not written. It does the same for a holder it left
   unwritten because its state could not be read. That stamp is outside any reader savepoint,
   so a failed stamp fails the drain's step for that family: the step's savepoint rolls back its
   owner and reader writes together, and the family's queue rows are kept for the next change.
   The next drain that rewrites the owner rebuilds them whole; otherwise the start pass does. The
   start pass,
   `backfill_reader_totals` after `backfill_task_totals`, stores each uncovered benchmark whole,
   each under its owner lock and in its own commit. It covers every custom benchmark and every
   id with an audience row, logs `leaderboard reader totals backfill benchmarks=<n> stored=<n>
   ms=<n>`, and fails the pass after the rest are stored, so the pass is retried.

## Consequences

- STA-878a changes no behavior: nothing in production calls the new functions. STA-878b writes
  the readers' rows and manifests in the drain and the start pass, and nothing reads them until
  STA-879.
- Every statement that writes a benchmark's owner rows also upserts its generation row. The
  migration's `CREATE TRIGGER` holds a SHARE ROW EXCLUSIVE lock on `leaderboard_task_totals`,
  which stops totals writes until its transaction commits, so it ships in its own release.
- On a scratch PostgreSQL 18 benchmark with 3,200 owner rows (2026-12-16), the triggers added 0.5 %
  to an owner rewrite (median 4,236 against 4,217 ms), and the readers' narrowed write added 67.2 ms
  (10.3 %) to the drain's one-family totals lap (median 720.1 against 652.9 ms).
- A reader whose access differs from the ordinary class, such as an organization member, an
  operator or the submitter of owner-only runs, is not covered by the shared answer. They keep
  today's live read until personal answers exist (STA-882).
- Comparing types strictly can replace a family that an untyped comparison would call equal.
  That costs a stored row and never shows a wrong answer.

## Rejected

- **Scoring live on each GET.** This is the read being replaced. On 2026-12-12, 12 of 35
  Standard GETs logged `viewer`, with a median of 1,876 ms against 577 ms for the other 23.
- **Filtering the owner's totals to each reader's access at read time.** Measured no faster
  and dropped on 2026-12-04 ([analyze board](../architectures/analyze-board.md)).
- **One answer per role or per organization.** Access depends on each account's own grants,
  submissions and memberships, so a pooled answer could show a member rows they may not read.
- **Folding replacements through the dataset creator rule.** It keeps the owner's family
  whenever the replacement has no rows, so a reader who lost every attempt would still see the
  owner's.
