---
okf_summary_path: okf/adrs/adr-0001-conversion-import-boundary.md
---

> **OKF summary:** [`okf/adrs/adr-0001-conversion-import-boundary.md`](../../okf/adrs/adr-0001-conversion-import-boundary.md)
> This legacy document remains the complete reference until migration is verified.

# ADR-0001: Separate Dataset Conversion from Harbor Import

- Status: Accepted
- Date: 2026-08-23

## Context

General Environments will ingest many evaluation datasets with different source layouts, criteria, graders, environments, and app requirements. Source conversion can be long-running, resumable, and source-specific. The application, however, should import datasets that are already canonical Harbor datasets into Postgres.

Combining conversion and import would make Postgres ingestion depend on every source format, conversion runtime, and external dataset location. Per-dataset import code would also duplicate identity, validation, provenance, and app-registration behavior.

The system needs a small onboarding interface: adding a dataset should normally add a source adapter and declarative mapping, not modify the core importer.

## Decision

Dataset onboarding is split into two modules with a canonical Harbor dataset at the seam.

### Conversion module

The conversion module maps a source dataset into an immutable canonical Harbor dataset outside Postgres.

Temporal is the intended orchestration host for long-running conversion workflows. Conversion logic remains behind an engine-agnostic adapter interface so the canonical output and importer do not depend on the Temporal SDK.

A source adapter provides:

- Source probing and version identity.
- Stable task enumeration.
- Source-to-Harbor field mapping.
- Source provenance and license metadata.
- Conversion diagnostics.

The shared conversion implementation owns:

- Harbor bundle generation.
- Criteria and environment normalization.
- App/component extraction.
- Content hashing.
- Determinism checks.
- Conversion manifests.
- Resumable workflow checkpoints.

Conversion completes only when it publishes a frozen Harbor dataset manifest that names every converted task, digest, provenance record, required app/component, validation result, and conversion failure.

### Import module

The import module accepts only an already-converted canonical Harbor dataset manifest and imports validated records into Postgres.

Its interface is conceptually:

```text
import_harbor_dataset(manifest_location, expected_digest) -> ImportReport
```

The importer owns:

- Manifest and digest validation.
- Harbor task parsing.
- Stable dataset and task identity.
- Idempotent Postgres writes.
- Provenance persistence.
- Existing-record conflict detection.
- Catalog app/component resolution.
- Import diagnostics and atomic failure behavior.

The importer does not read native source formats, run source adapters, invoke Temporal workflows, or silently repair invalid converted output.

## Canonical seam

The conversion/import seam is a versioned Harbor dataset manifest. The manifest must bind:

- Dataset identity and source revision.
- Converter identity and version.
- Manifest format version.
- Every task identity and Harbor bundle digest.
- Criteria and verifier topology summary.
- Referenced app/component digests.
- Conversion and validation status.
- License and provenance metadata.

The manifest is content-addressed. Re-importing the same manifest is idempotent. Reusing an identity with different bytes is a conflict, not an update.

## Unknown app handling

When conversion discovers an unknown MCP server or app:

1. Conversion emits a complete proposed app/component definition.
2. Import registers it as private and bound to the imported dataset.
3. Private imported tasks may reference it.
4. It remains absent from the shared catalog until the existing security-review and promotion path approves it.

Private registration records observed transport, command, arguments, install content, tools, destructive flags, credential names, statefulness, seed digest, and dump behavior. Credential values are never imported.

A raw dataset import can therefore only under-share. It cannot publish an unreviewed component globally.

## Data flow

```text
Native dataset
    |
    v
Source adapter
    |
    v
Temporal conversion workflow
    |
    v
Immutable Harbor bundles + versioned manifest
    |
    v
Harbor dataset importer
    |
    +--> Postgres dataset/task records
    +--> private dataset-bound app records
    +--> provenance records
    +--> import diagnostics
```

## Failure behavior

Conversion failures are durable workflow outcomes and remain outside Postgres import until a manifest is published.

Import fails closed when:

- Manifest identity or digest is invalid.
- A task digest differs from the manifest.
- A required Harbor file is missing or malformed.
- Two records claim one identity with different bytes.
- App/component provenance is incomplete.
- A private app definition attempts shared publication.

An import failure does not partially publish a dataset. Resuming the same validated manifest converges without duplicating records.

## Minimal dataset onboarding

A new source format should normally provide:

```text
datasets/<adapter-name>/
  adapter.py
  mapping.toml
  fixtures/
```

`mapping.toml` contains declarative aliases and mappings. `adapter.py` is required only for source behavior that cannot be represented declaratively.

A new dataset already in a supported source format needs only source configuration and provenance. A canonical Harbor dataset needs no source adapter and can enter directly through the importer.

## Acceptance

The initial conformance corpus uses a frozen, stratified sample of approximately 16 datasets or tasks, including tasks from the portfolio's documented canonical reference conversions. The historical `128` figure is a corpus-size approximation, not a reference artifact. The sample covers ordinary and edge-case source shapes, multi-step and shared-verifier topology, stateful and stateless apps, criteria variation, and failed conversions.

The decisive extensibility test is:

> Add a previously unseen dataset using only a new adapter/mapping package, or import an already-canonical Harbor dataset directly, without modifying core importer files.

Additional acceptance:

- Two conversions of identical source bytes produce identical manifests and bundle digests.
- Re-importing one manifest changes no Postgres rows.
- Identity reuse with different bytes fails closed.
- Unknown apps are private and dataset-bound after import.
- Shared catalog promotion requires a separate review action.
- Conversion can resume independently from Postgres availability.
- Import can run independently from source-dataset availability.

## Consequences

- Source-specific complexity remains local to adapters.
- Temporal workflow failures do not become partial Postgres imports.
- Postgres ingestion has one canonical Harbor interface.
- Already-converted datasets avoid unnecessary reconversion.
- App discovery is dynamic without weakening catalog review.
- Converter and manifest versioning become compatibility contracts.
- The system must retain immutable converted artifacts or another content-addressed location from which manifests can be verified and re-imported.
