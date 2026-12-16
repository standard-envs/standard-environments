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
   as they are.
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
   replacements with a manifest per benchmark and audience (families compared, replacement
   keys, expected row counts), so an empty replacement and a missing one differ. STA-878c
   routes the changes that make them stale. STA-879 to STA-882 serve them on GETs and Zero
   and add personal answers. STA-363 closes when no custom benchmark GET scores live.

## Consequences

- STA-878a changes no behavior: nothing in production calls the new functions.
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
