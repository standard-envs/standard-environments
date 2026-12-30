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

1. **Announce additions.** When the new list only adds tables or columns, converge
   refreshes Zero's stored list, alters the publication and calls Zero's own
   `update_schemas()` in one transaction. The generation stays, so nothing restarts.
2. **Lend two permissions.** Converge grants the Zero login `MAINTAIN` and `SELECT (ctid)` on
   the tables that changed, and no others. The next converge revokes both.
3. **The launcher opens Zero's schema.** At each start, as the schema's owner, it turns on
   `ddlDetection` when the schema is at the version the pinned Zero writes, and off otherwise,
   because Zero's upgrade fails under this login with it on. With it on, it grants the migrator
   `USAGE` on `ge_display_0`, `SELECT, UPDATE` on `publishedSchema` and `SELECT` on
   `shardConfig`. These stay granted. The tables hold no user data, but `publishedSchema` holds
   the secret Zero checks on each announced change, which `update_schemas()` reads as its caller.
4. **Everything else copies afresh.** A removal, or a schema the launcher has not
   opened, moves the generation and notifies as before.
5. **The generation alone marks a replica.** The launcher no longer compares a digest of the
   table list, which an addition changes.

## Alternatives considered

- **Leave the two permissions granted.** Rejected: the login would hold them on every published
  table between releases, for a copy that runs once.
- **Let Zero's login announce the change after the migration commits.** Rejected: a write to a
  new column could then reach a replica that does not have the column.

## Consequences

- An addition in the release that first ships this still copies every table, since Migrate runs
  before the launcher that opens the schema. So does one after a Zero upgrade that changes its
  schema version, until the launcher has started once more.
- A migration run before a copy finishes takes the permissions back, so Zero cannot retry that
  copy if it fails.
- Converge changes privileges after the `ALTER`. Granting first deadlocked with an autovacuum
  on the same table (2026-12-30).
- Cloud SQL and a blue/green swap that restores a backup were not tested before the merge.
