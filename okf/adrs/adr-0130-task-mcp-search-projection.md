---
type: adr
title: "ADR-0130: Store named MCP servers in a compact task projection"
description: "Project named MCP servers from generated documents in the same transaction as the metadata import."
tags: [adr, catalog, search, zero]
timestamp: "2026-12-31"
status: stable
sources:
  - "services/api/migrations/versions/20261231_task_search_mcps.py"
  - "services/api/src/ge_api/services/task_search_mcps.py"
related:
  - "okf/adrs/adr-0119-ranked-dual-tantivy-search.md"
  - "okf/adrs/adr-0123-add-to-live-sync-in-place.md"
  - "okf/adrs/adr-0124-every-page-reads-from-zero.md"
  - "okf/architectures/task-metadata-documents.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1347"
---

# ADR-0130: Store named MCP servers in a compact task projection

## Decision

Store one `task_search_mcps` row per task version with named MCP servers. The importer and
backfill call the extractor that supplies Search v2's named MCP field. They write the names
with the task UUID and exact digest or remove the row when the document has no names.

The task foreign key cascades task deletion. Keeping the foreign key on `tasks` lets the migration
leave `task_metadata_documents` free of DDL locks. A direct SQL deletion of a metadata document
would leave its projection behind.

Apply the schema migration and run the [backfill](../architectures/task-metadata-documents.md#named-mcp-servers)
before enabling the [ranked Zero reader](../architectures/zero-display-sync.md#ranked-search-display).
An absent row can mean either that backfill has yet to reach the task or that its document
has no named servers. After backfill, the reader can clear names when the importer removes a row.
