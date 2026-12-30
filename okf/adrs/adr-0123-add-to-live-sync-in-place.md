---
type: adr
title: "ADR-0123: A release adds tables and columns to live sync while Zero runs"
description: "Migrate's converge announces an addition to the running Zero, which copies only what was added, with MAINTAIN and SELECT (ctid) on those tables until the next converge; any other publication change still copies every table."
resource: "services/api/src/ge_api/db/zero_publication.py"
tags:
  - adr
  - zero
  - database
status: draft
timestamp: "2026-12-30"
sources:
  - "services/api/src/ge_api/db/zero_publication.py"
  - "services/zero/src/in-place.ts"
  - "services/zero/src/publication-fingerprint.ts"
related:
  - "okf/architectures/zero-display-sync.md"
  - "okf/runbooks/approved-database-migrations.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1354"
---

# ADR-0123: A release adds tables and columns to live sync while Zero runs

## Context

Every change to the published tables moved the publication's generation, which made Zero
restart and copy every table again. Live sync was down for that copy, 3 to 8 minutes in the
Cloud SQL log (`infra/zero/README.md`, step 4). Moving page reads to Zero adds tables often.

Zero 1.12 can add a table or column to a running replica, but two things stop it on Cloud SQL,
where its login is no superuser. It cannot create the event triggers that announce a change,
and its copy of the added data locks the table and pages by `ctid`, which the login's column
grants do not allow.

## Decision

1. **Announce additions.** When the new list only adds tables or columns to the list Zero was
   told of last, converge refreshes Zero's stored list, alters the publication and calls Zero's own
   `update_schemas()` in one transaction. The generation stays, so nothing restarts.
2. **Lend two permissions.** Converge grants the Zero login `MAINTAIN` and `SELECT (ctid)` on
   the tables that changed, and no others. The next converge revokes both.
3. **The launcher opens Zero's schema.** At each start, as the schema's owner, it turns on
   `ddlDetection` when the schema is at the version the pinned Zero writes, and off otherwise,
   because Zero's upgrade fails under this login with it on. At that version it grants the migrator
   `USAGE` on `ge_display_0`, `SELECT, UPDATE` on `publishedSchema` and `SELECT` on
   `shardConfig`. These stay granted. The tables hold no user data, but `publishedSchema` holds
   the secret Zero checks on each announced change, which `update_schemas()` reads as its caller.
4. **Everything else copies afresh.** A removal, a schema the launcher has not opened, or a
   publication that differs from Zero's stored list moves the generation and notifies as before.
5. **A change nobody announced copies afresh.** With detection on, Zero does not compare the
   publication itself, and crashes at every start on the first row of a table it does not know.
   So at each start the launcher compares the published table and column names with the one list
   that says what Zero holds. If detection was already on, that is Zero's stored list. If it was
   off, Zero may have copied afresh without storing a list, so every replica's first-copy list
   must match instead. On a difference it sets `resetRequired` in
   `"ge_display_0/cdc"."replicationConfig"`, the flag Zero itself sets to copy afresh. It then
   stores the list as it stands. Converge makes the same comparison before an addition (item 1).
6. **The generation alone marks a replica.** The launcher no longer compares a digest of the
   table list, which an addition changes.
7. **An error while opening the schema is logged.** Zero starts without it.

## Alternatives considered

- **Leave the two permissions granted.** Rejected: the login would hold them on every published
  table between releases, for a copy that runs once.
- **Let Zero's login announce the change after the migration commits.** Rejected: a write to a
  new column could then reach a replica that does not have the column.

## Consequences

- An addition in the release that first ships this still copies every table, since Migrate runs
  before the launcher that opens the schema. So does one after a Zero upgrade that changes its
  schema version, until the launcher has started once more.
- Updates can arrive late while Zero copies, because copied rows and live changes share one stream.
  At 100,000 rows in each of two tables on a busy test machine (2026-12-30) the worst delay per
  run ranged from 0.3 to 11.2 s, and the longest was in the run with the slowest copy (51 s). None
  refused a connection. Full copies run beside five of them refused connections for 5.7 to 10.5 s
  and were 10.2 to 12.2 s late in the four where that was measured.
- A migrate run takes the permissions back even if the copy has not started or has to retry.
  The added data then stays missing while the rest of sync runs, until the generation moves
  (`okf/runbooks/approved-database-migrations.md` has the statements). Measured at 100,000 rows
  on 2026-12-30: still missing after 20 s, and whole 7 s after the generation moved.
- After someone takes a table away by hand, Zero serves its old rows until Zero next starts or a
  release changes the list. If they put the table back before either, the lists match again and
  rows written in between stay missing until the generation moves. The second case follows from
  the comparison and was not run.
- The first Zero upgrade that changes its schema version copies every table once when an
  addition was applied in place before it: detection is off for that start, and Zero compares
  the publication with the list the replica was first copied with. Seen with a launcher pinned
  to another version; a real upgrade was not tested.
- Converge changes privileges after the `ALTER`. Granting first deadlocked with an autovacuum
  on the same table (2026-12-30).
- Cloud SQL and a blue/green swap that restores a backup were not tested before the merge.
