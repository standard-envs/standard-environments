---
type: adr
title: "ADR-0002: Content-Addressed Storage and Immutable Task Bundles"
description: "Architectural Decision Record mandating SHA-256 content addressing for task bundles, layered manifests, and execution evidence across all storage layers."
resource: "packages/ge-core/src/ge_core/adapters/gcs_storage.py"
tags:
  - adr
  - cas
  - immutability
  - storage-architecture
  - gcs
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/planning/task-store-architecture.md"
  - ".notes/tickets/PROGRESS.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/content-addressed-storage.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
depends_on: []
implements: []
supersedes:
  - ".notes/planning/task-store-architecture.md"
---

# ADR-0002: Content-Addressed Storage and Immutable Task Bundles

## Status
Accepted

## Date
2026-08-24

## Context
As the repository scales to support dozens of benchmark suites and thousands of evaluation tasks, managing task files, prompt variants, Docker configurations, and evaluation artifacts via mutable filesystem paths or database BLOB columns creates major operational hazards:
- Risk of silent task mutation or drift over time.
- Inability to guarantee historical benchmark reproducibility across model evaluation campaigns.
- Severe database bloat and performance degradation when storing archives directly in PostgreSQL rows.
- Difficulties in sharing common base filesystem layers and test assets across related tasks.

## Decision
We mandate **SHA-256 Content-Addressed Storage (CAS)** for all task bundles, file layers, manifests, and retained trial evidence:

1. **Cryptographic Content Addressing**: Every file, directory bundle, and manifest is addressed exclusively by its SHA-256 hex digest (`sha256:<64_hex_chars>`).
2. **Postgres Relational Separation**: Retained bundles and raw evidence remain in object storage. PostgreSQL stores their digests and derived indexes; the versioned display projections described below are a narrow exception for UI reads. Signed temporary URLs are not persisted.
3. **Storage Tier Hierarchy**:
   - Git repository: Source code and reviewable adapter definitions.
   - GCS / Local CAS: Raw immutable blobs, layer tarballs, and trial evidence.
   - PostgreSQL: Relational indexes, task metadata, search vectors, and dataset version memberships.
   - OCI Registry: Container images resolved by sha256 digests.
4. **Copy-on-Write Immutability**: Any modification to a task in the UI or CLI produces a new bundle with a new digest, leaving the original bundle unchanged.

## Consequences

### Positive
- Strict, tamper-proof reproducibility of all evaluation trials.
- Significant storage savings through layer and blob deduplication.
- Database remains lean and fast, dealing only with relational metadata and cryptographic keys.

### Negative
- Requires a local CAS emulator or GCS bucket setup during local development.
- Garbage collection policies must be maintained to prune unreferenced historical blobs.

## Implementation status — 2026-09-05

The SHA-256 authority decision remains historical. The current GCS adapter uses `sha256/aa/bb/<digest>` keys; see the corrected [storage architecture](../architectures/content-addressed-storage.md). The broad guarantees in this ADR are design requirements, not a fresh runtime attestation. Full adapter verification remains in the [triage](../research/okf-freshness-triage.md).

## Derived display content — 2026-10-18

Task workspaces may retain verified instruction, task configuration and criteria in
`task_display_projections`. Completed trial playback may retain scrubbed ATIF metadata
and ordered step fragments in `trial_display_projections` and `trial_display_chunks`.
These are replaceable read models, keyed by retained source revision and projector
version; trajectory rows also bind to the scrub policy and retained scrub material.
Each fragment is at most 128 KiB. Source changes invalidate the derived rows in the
same transaction, and purging a run removes its derived playback content.

Raw bundles, native transcripts and trajectory files remain in their existing stores.
Neither PostgreSQL nor the optional Zero replica becomes the evidence authority.
The durable preparation queue and explicit backfill can rebuild the derived rows.
See [prepared display reads](../architectures/prepared-display-reads.md).
