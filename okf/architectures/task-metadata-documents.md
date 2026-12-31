---
type: architecture
title: "Task metadata documents"
description: "Generated per-task metadata in task_metadata_documents and the ge-ingest task-metadata-import command that loads it."
resource: "services/api/src/ge_api/services/task_metadata_import.py"
status: draft
tags: [architecture, catalog, backfill]
sources:
  - resource: "services/api/src/ge_api/db/tables/task_metadata.py"
  - resource: "services/api/migrations/versions/20261106_task_metadata_documents.py"
  - resource: "services/api/src/ge_api/cli.py"
covers:
  - "services/api/src/ge_api/db/tables/task_metadata.py"
  - "services/api/src/ge_api/services/task_metadata_import.py"
  - "services/api/src/ge_api/services/task_search_mcps.py"
  - "services/api/migrations/versions/20261106_task_metadata_documents.py"
  - "services/api/migrations/versions/20261108_task_metadata_search_text.py"
  - "services/api/migrations/versions/20261231_task_search_mcps.py"
  - "services/api/tests/test_task_metadata_import.py"
  - "services/api/tests/test_task_search_mcps.py"
related:
  - "okf/architectures/prepared-display-reads.md"
  - "okf/runbooks/controlled-taxonomy-rollout.md"
---

# Task metadata documents

`task_metadata_documents` holds one generated JSON document per task version. The
benchmark builder's grep reads it, and a catalog text search reads a copy of its values in the
search index (`okf/architectures/catalog-search-index.md`, `okf/architectures/benchmark-builder.md`).
The workspace API, the web app, Zero and dataset listing pages do not touch the table,
and generated text is never written to `tasks.summary`, which ingest copies from `task.toml`.

## Table

- `task_id` is the primary key. `(task_id, digest)` is a foreign key to
  `tasks (task_id, digest)` with ON DELETE CASCADE, so a document names the exact
  bytes it describes and goes when its task is deleted.
- `instruction_sha256` is the hash of the instruction the document was written
  from (64 lowercase hex, checked).
- `document` (JSONB) is the plugin record minus `generator`; `generator` (JSONB)
  is the plugin version, model and prompt hash. Both are replaced whole.
- `search_text` is generated from `document` and stored: one named line per field in
  `SEARCH_LINES` (`summary: …`, `mcp_servers: […]`, `difficulty: hard`). A line break inside
  a value is folded to a space, so `^name:` holds a pattern to one field. Postgres rebuilds the
  column with the document, so it cannot go stale and the import never writes it. A new field is
  a row in `SEARCH_LINES` and a migration rewriting the column.
- `ix_task_metadata_documents_search_text` is a GIN index on `search_text` with `gin_trgm_ops`
  (`pg_trgm`, installed by the same migration), which serves the case-insensitive regex match that
  builder grep uses. It took 108 MB and about 10 s to build over all 152,842 real records on a
  laptop, where a grep went from 0.25-0.71 s to 4-38 ms for most patterns.
- New task versions and forks get no document until one is imported, so builder grep does
  not see them until then; ordinary search still does.

## Import

The records come from the plugin's `task-metadata export`, one `<benchmark>.jsonl.gz` per
benchmark; decompress a file to pass it as `--input`.

`ge-ingest task-metadata-import --input FILE.jsonl` is a dry run; `--apply`
writes. `--report-json PATH` also saves the report, `--concurrency N` bounds
bundle reads (default 8), and `--generator JSON` supplies a generator for
records that carry none. It prints the report as JSON and, like the other
backfills, exits 1 when any record was refused.

Each line is resolved in this order:

1. `dataset` is matched to `dataset_pipeline_definitions.dataset_root`, then to
   the current publication (`current_publication_ids()`) by `catalog_dataset_id`.
   Only active definitions count, so a retired root is no alias for a current
   dataset. One folder can feed several catalog datasets (`enterpriseops` has
   four active definitions: the base set and three `plus` sets).
2. Each such publication's `canonical_dataset_tasks` row with
   `bundle_path = tasks/<task>` gives a task version, and every one of them gets
   the document.
3. The stored bundle's first instruction (`resolve_instruction_path`) is hashed;
   a mismatch with the record's `instruction_sha256` skips it as
   `stale_instruction` (regenerate it), and a bundle that cannot be read skips it
   as `unreadable` (retry it).
4. A missing row is inserted, a row whose `document`, `generator` or hashes
   differ is replaced, and an identical row is left alone.

The report counts `written`, `replaced`, `unchanged`, `shared` (a version
another folder's record already wrote: identical tasks in two benchmarks share
one row, and the first record that passes its checks wins), `unknown_dataset`, `unknown_task`,
`stale_instruction`, `unreadable` and `invalid` (bad JSON, bad hash, no
generator, a NUL or a NaN or Infinity JSONB cannot store, or the same folder task twice in
the file), with up to 10 sample lines for each failure. Dry-run counts are what `--apply` would do. Apply commits every 500
records, so an interrupted run keeps what it finished and a re-run reports
those as `unchanged`.

Run it like the taxonomy rollout: from a merged checkout, dry run first. The
command reads task bundles from the configured object storage, outside any
database transaction: each batch's lookup ends before its bundles are read, and
a dry run commits nothing and leaves nothing open.

## Named MCP servers

The metadata importer commits `task_search_mcps` alongside each inserted or changed
document. Each row has the task UUID, exact digest and non-empty array of names from
`mcp.servers[*].name`. The Search v2 extractor strips surrounding whitespace and
deduplicates names in document order. A replacement with no names removes the
projection row. Deleting a task cascades to its document and its MCP row.
The [ranked Zero query](zero-display-sync.md#ranked-search-display) reads the
compact projection for visible task versions.

After deploying the updated importer and finishing any imports started by the
previous version, run `ge-ingest task-search-mcps-backfill --batch-size N` to project existing
documents. The command locks and commits one task UUID-ordered batch at a time.
`N` is the document count per transaction and must be positive.
The JSON result reports how many documents the command scanned. Run the
command again after interruption. It scans from the beginning and leaves equal
projection rows untouched.
