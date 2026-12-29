---
type: adr
title: "ADR-0118: An API Start Builds the Catalog Search Index Only When a Build Is Owed"
description: "Catalog triggers store the id of each transaction that changes the index's inputs, a build deletes the ids its snapshot held, and an API start asks for a build only for a stored id, a missing version or a version other code built."
resource: "services/api/src/ge_api/services/catalog_search_build.py"
tags: [adr, search, catalog, performance]
timestamp: "2026-12-29"
status: stable
sources:
  - "services/api/src/ge_api/services/catalog_search.py"
  - "services/api/src/ge_api/services/catalog_search_build.py"
  - "services/api/migrations/versions/20261229_catalog_search_changes.py"
related:
  - "okf/architectures/catalog-search-index.md"
  - "okf/adrs/adr-0026-library-search-over-zero-word-sets.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1573"
---

# ADR-0118: An API Start Builds the Catalog Search Index Only When a Build Is Owed

## Status

Accepted on 2026-12-29 for [STA-1573](https://linear.app/standard-environments/issue/STA-1573).

## Context

A catalog change sends a Postgres notice, and a notice sent while no API process listens is lost. So
every API start asked for a full index build, whether or not anything had changed. In the release logs
read for STA-1573, all 69 builds held the same 408,922 tasks and changed no Library word set. In the
six releases sampled for CPU, the new worker ran at 108 to 129% of a core on the two-vCPU production
host during the build, while the first pages after the release were slow.

The stored index cannot say whether the catalog changed: Tantivy names its segment files at random, so
two builds of the same rows have different digests.

## Decision

1. **Store what is owed.** The trigger functions that send `catalog_search_changed` also insert the
   transaction's id into `catalog_search_changes`. The key is the transaction, so catalog writers never
   wait on each other and a bulk write stores one row.
2. **Clear only what a build read.** A build reads the ids in its repeatable-read snapshot and deletes
   those ids in the transaction that announces the version.
3. **Name the builder.** Each version stores a digest of the queries, taxonomy, code and library releases
   that made it, so a release that indexes the same rows differently still rebuilds.
4. **Check, then ask.** An API start or listener reconnect asks when an id is stored, no version is
   stored, or the newest version has another builder or none. A notice asks without checking.

## Alternatives considered

- **One counter row.** Every catalog writer would lock it until commit.
- **Compare digests.** They differ on every build of a catalog that has tasks.
- **A hand-kept builder version.** A change that forgot to raise it would leave the old index serving.
- **Statement-level triggers.** They would save about 3 µs a changed row, and every row condition in
  the current triggers would have to be rewritten.

## Consequences

- A start with nothing owed starts no build. The first start after this ships builds once, because
  versions from before it have no builder.
- A start no longer repairs a change the triggers miss, so a new column the build reads needs its
  trigger. `test_every_column_the_index_reads_notifies` replays the migrations and checks the columns
  each remaining trigger names. It does not check their row conditions.
- Each changed row costs one more insert attempt: 5.34 µs against 2.08 µs a row on a bare table of
  100,000 rows (PostgreSQL 18.7, 2026-12-29).
- The effect on production's `GET /agents` is not measured. On two local cores with 100,000 synthetic
  tasks, the API's event loop got 0.87 of the CPU time it wanted beside a build and 1.00 without one.
  Production's 0.33 was not reproduced.
