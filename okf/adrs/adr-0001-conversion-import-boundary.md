---
type: adr
title: "ADR-0001: Separate Dataset Conversion from Harbor Import"
description: "Architectural Decision Record establishing the strict boundary between asynchronous dataset conversion and deterministic Postgres dataset import."
tags:
  - adr
  - dataset-conversion
  - dataset-import
  - boundary-seam
  - content-addressed
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources: []
verified:
  by: "claude/fold-docs-into-okf"
  at: "2026-10-03T18:32:42Z"
  method: "Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Compared the legacy file's section outline with this note before deleting it; no legacy text was ported. Earlier: automated-schema-check"
  details: "Docs folded into okf (2026-10-03): the frontmatter no longer names docs/adr/0001-dataset-conversion-import-boundary.md as its resource, source and superseded document, deleted with the docs/ tree. Body unchanged. This note is now the only committed copy of ADR-0001; the longer legacy text (data flow, minimal onboarding and acceptance sections) was not ported."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
depends_on: []
implements: []
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/adr/0001-dataset-conversion-import-boundary.md"
---

# ADR-0001: Separate Dataset Conversion from Harbor Import

## Status
Accepted

## Date
2026-08-23

## Context
General Environments ingests benchmark suites from diverse upstream repositories (e.g. APEX, SWE-bench, AgencyBench, WebArena). These upstream sources arrive in heterogeneous formats (Git repositories, Hugging Face arrow files, raw JSON/YAML task lists) and require non-trivial processing: downloading large files, generating task definitions, creating `task.toml` files, verifying image references, and registering associated apps/tools.

Previously, there was a risk that conversion logic would be directly embedded into database import scripts or synchronous API requests. This coupling leads to long-lived transactions, fragile error recovery, high blast radius when a single task fails, and potential state corruption in PostgreSQL.

## Decision
We decouple the dataset lifecycle into two distinct, independently testable phases separated by a strict, immutable contract:

1. **Dataset Conversion Module**:
   - Converts native/external datasets into canonical Harbor task bundles.
   - Operates completely outside the database.
   - Stores all generated artifacts, task files, and metadata in Content-Addressed Storage (CAS).
   - Produces a single, cryptographically verifiable artifact: `harbor-dataset-manifest.v1.json`.

2. **Harbor Import Module**:
   - Consumes only valid `harbor-dataset-manifest.v1.json` manifests and their CAS references.
   - Operates against the PostgreSQL database in a deterministic, fail-closed transaction.
   - Verifies referenced CAS digests before inserting metadata.
   - Registers tasks, dataset versions, and app relationships.

## Canonical Seam Contract
The canonical seam artifact is `harbor-dataset-manifest.v1.json`. The manifest defines:
- Dataset identity (`dataset_id`, `version`, `source_revision`).
- Converter identity (`name`, `version`).
- Task array (`ordinal`, `source_task_id`, `harbor_name`, `bundle_digest`, `bundle_manifest_digest`, `app_identities`).
- Provenance and validation summaries.

## Handling Unknown Apps & MCP Servers
- Any app or MCP server discovered during conversion that does not exist in the platform catalog is registered with `visibility = "private"`.
- Private apps are restricted to tasks within the originating dataset and cannot be selected globally until approved via administrative review.

## Failure Behavior
- **Fail Closed**: If any referenced CAS digest is missing, or if an invalid schema is encountered, the import transaction aborts with zero modifications.
- **Idempotency**: Importing an identical manifest multiple times results in a no-op with identical database state.

## Consequences

### Positive
- Heavy dataset conversion workloads run asynchronously without blocking API threads or database connections.
- Clean separation of concerns enables independent development and testing of dataset adapters.
- All imported tasks are permanently reproducible from CAS.

### Negative
- Requires maintaining the JSON schema definition for `harbor-dataset-manifest.v1.json`.
- Two-step execution requires workflow coordination via Temporal or CLI tooling.
