---
type: architecture
title: "Conversion and Import Boundary Architecture"
description: "Architectural separation between the asynchronous, long-running Dataset Conversion module and the deterministic, fast fail-closed Postgres Dataset Import module."
resource: "packages/ge-core/src/ge_core/dataset_pipeline.py"
tags:
  - architecture
  - dataset-conversion
  - dataset-import
  - boundary-seam
  - temporal
  - cas
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "docs/adr/0001-dataset-conversion-import-boundary.md"
  - ".notes/planning/116-m3-private-apps-design.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
verified:
  by: "claude-opus-5-5"
  at: "2026-10-03T01:28:04Z"
  method: "Bridge-safe task Compose (2026-10-02): added the Runnable Compose bullet; read against bundles.parse_bundle (COMPOSE_FILES through validate_compose_networks) and harbor_dataset_import._validate_task_snapshot (task_compose_refused with the task name); test_task_compose_admission.py green."
  details: "Earlier: automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/content-addressed-storage.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
supersedes:
  - "docs/adr/0001-dataset-conversion-import-boundary.md"
---

# Conversion and Import Boundary Architecture

## Executive Overview

The dataset ingestion pipeline in `general-environments` enforces a strict, decoupled boundary between **Dataset Conversion** and **Dataset Import**. This architecture guarantees that heavy, unvetted, or long-running transformations on upstream benchmark sources (such as APEX, SWE-bench, or AgencyBench) never contend with database transactions, introduce mutable state, or risk corrupting production relational models.

```
+-----------------------------------------------------------------------------+
|                            CONVERSION MODULE                                |
|  (Asynchronous Temporal Workflow, Isolated Workers, Untrusted Parser Ring)  |
|                                                                             |
|  Native Sources ---> Source Adapter ---> Normalization ---> CAS Bundles     |
|   (Git / HF / Zip)   (ge-adapter-*)      (task.toml)       (GCS / Local)    |
|                                                                   |         |
|                                                                   v         |
|                                                      harbor-dataset-manifest|
|                                                             .v1.json        |
+-------------------------------------------------------------------+---------+
                                                                    |
                                        CANONICAL ARTIFACT SEAM     |
                                        (Signed Manifest + Digests) |
                                                                    v
+-----------------------------------------------------------------------------+
|                               IMPORT MODULE                                 |
|          (Synchronous / Fast Fail-Closed Engine, Idempotent Transaction)    |
|                                                                             |
|  Validated Manifest ---> CAS Integrity Check ---> Postgres Database Write   |
|   (Schema v1 Guard)      (Digest Verification)     (Datasets / Tasks Rows)  |
+-----------------------------------------------------------------------------+
```

## The Two-Module Architecture

### 1. Conversion Module (Heavyweight, Asynchronous, Untrusted)

The Conversion Module operates out-of-band as an asynchronous pipeline orchestrated via Temporal workflows (`services/orchestrator/src/ge_orchestrator/dataset_workflow.py`):

- **Input Ingestion**: Ingests raw benchmark sources across varying formats (Hugging Face datasets, Git repositories, raw JSON/YAML specifications, or legacy APEX task graphs).
- **Transformation & Normalization**: Transforms heterogeneous source representations into standardized Harbor task directories containing `task.toml`, `instruction.md`, `environment/`, `solution/`, and `tests/`.
- **Content Addressing & Blob Emission**: Writes every generated file into Content-Addressed Storage (CAS) keyed by SHA-256 digests (`blobs/sha256/..`).
- **Seam Artifact Generation**: Synthesizes the canonical signed artifact: `harbor-dataset-manifest.v1.json`.
- **Isolation Guarantee**: The conversion engine executes in isolated worker sandboxes with zero direct write permissions to the production PostgreSQL database.

### 2. Import Module (Lightweight, Synchronous, Fail-Closed)

The Import Module (`packages/ge-core/src/ge_core/dataset_pipeline.py` and `services/api/src/ge_api/routers/datasets.py`) is the sole gateway to the relational database:

- **Manifest Ingestion**: Consumes exclusively valid, content-addressed `harbor-dataset-manifest.v1.json` payloads.
- **Fast Integrity Verification**: Verifies the manifest schema, validates cryptographic signatures, and asserts that all referenced task bundle digests exist in CAS.
- **Idempotent Atomic Commits**: Executes an atomic transaction writing dataset records, task rows, version indices, and app registrations into Postgres.
- **Fail-Closed Behavior**: If any digest is missing in CAS, any schema constraint fails, or duplicate task identities with conflicting hashes are detected, the entire import aborts with zero side effects.
- **Runnable Compose (2026-10-02)**: `parse_bundle` runs the runtime's own Compose check on `environment/` and `tests/` Compose files and on the `steps/<name>/tests/` Compose file of each step `task.toml` declares (`step_compose_files`; stored-bundle views read only those, each under 64 KiB by its recorded size, and a task with a malformed step list or more than 32 steps may ship none), so dataset import (dry run included), publish, upload and fork refuse a task whose Compose could never start. The importer reports it as `task_compose_refused` with the task name, file and reason (`services/api/src/ge_api/services/harbor_dataset_import.py`).

## Canonical Seam Contract: `harbor-dataset-manifest.v1.json`

The seam between Conversion and Import is strictly mediated by the v1 manifest schema defined in [harbor-dataset-manifest-v1.md](../schemas/harbor-dataset-manifest-v1.md).

```json
{
  "manifest_version": "v1",
  "dataset_id": "apex-agents-v1",
  "version": "1.0.0",
  "source_revision": {
    "repo_url": "https://github.com/general-environments/apex-eval",
    "commit": "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
    "tree_digest": "sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
  },
  "converter": {
    "name": "ge-adapter-apex",
    "version": "0.4.2"
  },
  "tasks": [
    {
      "ordinal": 0,
      "source_task_id": "apex-001",
      "harbor_name": "task-apex-001__aBcDeF",
      "bundle_digest": "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
      "bundle_manifest_digest": "sha256:5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
      "app_identities": ["app-sqlite-tools"]
    }
  ]
}
```

## Private App and BYO-MCP Ringfencing

To support novel benchmark environments containing custom Model Context Protocol (MCP) servers or bespoke applications without compromising security:

1. **Automatic Ringfencing**: Any application or MCP server discovered during dataset conversion that does not match a verified platform catalog entry is registered with `visibility = "private"`.
2. **Dataset-Scoped Access**: Private apps are strictly scoped to trials executing tasks from the originating dataset.
3. **Promotion Workflow**: Private apps cannot be shared across datasets or selected in the authoring UI until an administrator promotes them through the security review gate.

## Operational & Reliability Invariants

1. **Zero Database Polling for Conversion**: Conversion tasks execute as stateful Temporal workflows; workers do not maintain open database connections during multi-hour conversions.
2. **Strict Idempotency**: Re-submitting an identical manifest results in a `304 Not Modified` response with 0 rows altered.
3. **Replay Reproducibility**: Because all bundle files and layered manifests reside in CAS, any historical task state can be reconstructed bit-for-bit without querying the original upstream data source.
