---
type: adr
title: "ADR-0127: A benchmark group's submitter and active flag are a row of their own"
description: "A database trigger keeps run_group_activity, one small row per custom benchmark run group, in the commit that stores the group's summary, so a page can learn both through Zero without syncing every summary."
resource: "services/api/migrations/versions/20261230_run_group_activity.py"
tags:
  - adr
  - zero
  - database
status: draft
timestamp: "2026-12-30"
sources:
  - "services/api/migrations/versions/20261230_run_group_activity.py"
  - "services/api/src/ge_api/services/run_group_summaries.py"
  - "services/zero/src/schema.ts"
  - "services/zero/src/queries.ts"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/data/custom-benchmarks-hooks.ts"
  - "web/src/data/analyze-run-ownership.ts"
related:
  - "okf/adrs/adr-0123-add-to-live-sync-in-place.md"
  - "okf/adrs/adr-0124-every-page-reads-from-zero.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1149"
  - "https://linear.app/standard-environments/issue/STA-1217"
---

# ADR-0127: A benchmark group's submitter and active flag are a row of their own

## Context

A benchmark page needs two facts about every run group it lists: who submitted it and
whether any of its trials is queued or running. Both sit inside `run_group_summaries.summary`,
so learning them through Zero means syncing every group's whole summary.
`runGroups.idsForSource` syncs ids alone and carries neither fact.

## Decision

1. **One small row per custom benchmark group.** `run_group_activity` holds `group_id`,
   `submitted_by` and `active`. Dataset groups have none. NULL means unknown: `active` is
   NULL when the summary's trial data is withheld or a count is not a whole number, and
   `submitted_by` is NULL when it is blank or the summary's column and JSON disagree. Both are
   NULL when the JSON names another group.
2. **A trigger writes it.** `project_activity` on `run_group_summaries` runs in the commit
   that stores the summary, whichever worker or route wrote it, and writes nothing when
   neither fact moved. The calculator stays the only source of the numbers.
3. **The worker fills older rows.** The migration creates the table empty. At worker start
   `fill_activity` writes the row of each custom benchmark group that has a summary and no
   row, one commit per group, so a restart carries on where it stopped.
4. **It is read through a listed group.** `runGroups.activityForSource` returns the groups
   `runGroups.idsForSource` returns for a custom benchmark, by the same stored keys, each
   with its row. A group with no row yet stays listed without one, so a reader can tell
   "not stored yet" from "not active".
5. **A control reads its answer under the group's lock.** Cancel, pause and resume commit,
   then `store_answer` takes the group's summary lock before it reads what to store. Before
   this, the answer was read first, and a worker pass that committed in between was
   overwritten with older numbers until the next pass.

## Alternatives considered

- **Generated columns on `run_group_summaries`.** Rejected: adding a stored one rewrites the
  whole table under an exclusive lock, and a query on that table still brings `summary`.
- **Write the row in Python beside the summary.** Rejected: an older worker running during
  a release or after a rollback would store a summary and leave the row behind.
- **Fill the table in the migration.** Rejected: one statement over every stored summary
  would hold the migration's transaction, and its locks, for the whole fill.

## Consequences

- The custom benchmark page's settle refresh reads the query (`useMembersRefreshOnSettle`,
  STA-1149), so opening the page no longer syncs every group's summary for it. SE Analyze's
  ownership check reads the same query for `submitted_by` (`useAnalyzeRunOwnership`, STA-1217),
  so opening that tab syncs no summary either. A pooled run whose submitter is NULL is asked of REST.
- The row is one answer for every reader. REST calculates a group's full numbers for its own
  submitter even when its trial data is withheld from others, so for those groups REST can say
  "active" or "not active" where this row says unknown. The settle refresh asks REST, by
  id, for each unknown group whose stored submitter is the viewer or is NULL, and for no other.
- Measured on a busy test machine (2026-12-30, PostgreSQL 18.7, Zero 1.12, 255 custom
  benchmark groups). In four runs the running Zero took the new table in place with no restart
  and no refused connection. An open tab's updates were at worst 143, 172, 173 and 661 ms late.
  In five runs a stored-summary write took 0.1 to 0.5 ms longer (median) with the trigger, wrote
  no more WAL when neither fact moved, and the fill took 8 to 11 ms a group.
- The first production fill's size and time are not known; no production read was made for them.
