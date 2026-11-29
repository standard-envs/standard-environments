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
sources: []
verified:
  by: "claude/fold-docs-into-okf"
  at: "2026-10-03T18:32:42Z"
  method: "Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: Bridge-safe task Compose (PR 659, 2026-10-03): the Runnable Compose bullet read against bundles.parse_bundle, bundle.step_compose_files and harbor_dataset_import._validate_task_snapshot; test_task_compose_admission.py green. The Fail-Closed bullet is main's (PR 662)."
  details: "Docs folded into okf (2026-10-03): the frontmatter no longer names docs/adr/0001-dataset-conversion-import-boundary.md as a source and superseded document, deleted with the docs/ tree. Body unchanged. Earlier: OKF sweep (2026-10-02): read the module, seam, invariants and diagram passages against harbor_dataset_import.py (HarborDatasetManifestV1, ImportReport), harbor_dataset_publish.py (precheck duplicate path, record_terminal) and dataset_activities.py (session_scope uses, publish activity). Review fix (2026-10-03, round 3): read it against ingest_dataset, _ingest_one_task and _upsert_dataset in ge_api/services/ingest.py and the dataset command in ge_api/cli.py. Review fix (2026-10-03, round 4): read it against the session_scope uses in ge_orchestrator/dataset_activities.py. Review fix (2026-10-03, round 5): read it against record_terminal in ge_api/services/harbor_dataset_publish.py and its call in the publish activity in ge_orchestrator/dataset_activities.py. Earlier: automated-schema-check OKF sweep (2026-10-02): import module now names HarborDatasetImporter and PostgresDatasetPublisher called by the publish activity; signature and signed-manifest claims removed; example manifest replaced by the top-level shape; 304 claim replaced by the duplicate import report; worker database claims narrowed. Review fix (2026-10-03, round 3): the sole-writer claim is scoped to canonical v1 publications, and the older ge-ingest dataset directory ingest is named as a second writer of Dataset and Task rows. Review fix (2026-10-03, round 4): the session-scope sentence names the publish activity's short sessions for the requesting User and the import attempts. Review fix (2026-10-03, round 5): Fail-Closed Behavior says an aborted import writes no dataset, task or app rows but does leave an import_attempts receipt."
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
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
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
                                        (Manifest + Digests)        |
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
- **Seam Artifact Generation**: Synthesizes the canonical artifact: `harbor-dataset-manifest.v1.json`.
- **Isolation Guarantee**: The conversion stages run in isolated worker sandboxes and write no dataset or task rows; they update only the pipeline run's own state row. In this pipeline, catalog rows are written only by the publish stage described below.

### 2. Import Module (Lightweight, Synchronous, Fail-Closed)

The Import Module is `HarborDatasetImporter` (`services/api/src/ge_api/services/harbor_dataset_import.py`, which validates the manifest) and `PostgresDatasetPublisher` (`services/api/src/ge_api/services/harbor_dataset_publish.py`, which writes the rows). The `publish` activity in `services/orchestrator/src/ge_orchestrator/dataset_activities.py` calls them. For a canonical v1 publication they are the only path that writes catalog rows. The older directory ingest, `ge-ingest dataset` on a `dataset.toml` tree (`ingest_dataset` in `services/api/src/ge_api/services/ingest.py`), still inserts `Dataset` and `Task` rows without this publisher. The canonical path:

- **Manifest Ingestion**: Consumes exclusively valid, content-addressed `harbor-dataset-manifest.v1.json` payloads.
- **Fast Integrity Verification**. The importer validates the canonical manifest, rejects unknown fields and verifies the content and receipts for newly stored objects. The full path validates and snapshots the envelope's payload. The registered worker can instead authenticate current layer bytes, read carried task content through verified CAS streams, and snapshot only objects it cannot prove from the pinned predecessor. Manifests carry digests.
- **Idempotent Atomic Commits**: Executes an atomic transaction writing dataset records, task rows, version indices, and app registrations into Postgres. Each per-task step runs as one statement for the whole task list (2026-11-26: a 14,042-task publish sent about 16 statements a task and held its transaction open 139 min). Before upload, the publisher reads a registered run without locking and refuses a missing or finished run early. In the publication transaction, it locks publication identities, writes and flushes the dataset/task or license changes and the accepted receipt, then takes `FOR SHARE` on the run row as its last statement before commit. If the run is missing or finished at that point, the transaction rolls back with `publication_run_finished`. The API sets a 30-second lock timeout for cancellation writes. If one waits longer than 30 seconds for the final publication lock, the cancel route returns its existing 503 error. Run-less CLI imports do not pass a run ID and skip this check. The steps are the identity locks (`lock_keys`), the identity-conflict check (`_classify_locked`), indexing (`index_prepared_bundles`, with `orgs.org_refusals`), the legacy labels (`task_taxonomy.resolve_taxonomies`, which reads the terms and asked aliases once) and the taxonomy classification runs (`persist_controlled_taxonomy`). Org existence and membership are read once however many orgs the tasks span, and label terms once however many label pairs they carry. Only the batched inserts grow with the task count, by one statement per 1,000 rows, and a label new to the vocabulary adds its one term insert. The classification runs send their NULL columns as NULL (`render_nulls`), so runs with and without a `fallback_reason` share one INSERT, and the near-match suggestions go in as one `unnest` INSERT of any size, since a VALUES row each would pass asyncpg's 32,767 binds at 4,682 suggestions. `test_harbor_dataset_publish_statements.py` holds a six-task publish across three orgs and label pairs, every other task a low-confidence best guess, then its version 2, to a two-task one's statement count. A refusal still names the same first task as before.
- **Registered predecessor pin**. With reuse enabled, the worker resolves the pin after validating the target's header and before validating objects. With reuse disabled it resolves after full validation. A candidate's read is bounded by the existing manifest allowance for its recorded task count. An unreadable or unverifiable candidate records full. Publish retries and replay preserve the decision, and a pinned manifest that cannot be reverified refuses the import. Both paths publish the full manifest and retain the full declared-object presence check.
- **Fail-Closed Behavior**: If any digest is missing in CAS, any schema constraint fails, or duplicate task identities with conflicting hashes are detected, the entire import aborts and writes no dataset, task or app rows. The refusal itself is kept: the `publish` activity hands a refused or unsupported report to `record_terminal`, which commits one `import_attempts` receipt in its own transaction. Before opening the publication transaction, the publisher uses one `all_exist` call for the full declared set. Sparse publication also passes the expected size for every declared object, including on a duplicate replay or before a metadata-only update. A missing object or a wrong size in that check refuses with `publication_conflict`. An incomplete GCS batch, malformed required metadata or a provider error stops the publication. A retry of a transient GCS failure asks for the entire affected batch again.
- **Runnable Compose (2026-10-28)**: `parse_bundle` runs the runtime's shared Compose check on `environment/` and `tests/` files and the verifier file of each declared step (`step_compose_files`; stored-bundle views keep the 64 KiB file bound and read every step `declared_step_names` accepts). The step count has no fixed cap (256 until 2026-11-10): each step ships its own `instruction.md`, so `declared_step_names` refuses a list longer than the bundle's 100,000-entry limit (`MAX_BUNDLE_ENTRIES`) before any per-step work, and a stored view keeps only its 64 MiB total, with no file-count limit (1,024 until then). Async callers (upload, stored upload, fork, draft gate projection, review mint, draft quality check, gate run preparation and `ingest_dataset`) run it in a worker thread, through `parse_bundle_off_loop` or `asyncio.to_thread`, and a stored view's file expansion (`load_manifest_tree`) parses Compose in one too, since checking 256 steps of 64 KiB Compose took 16-21 s. The image-source and runtime inspections that parse Compose (submit admission, owner trust, image inventory, runtime backfill, the worker's image publish check, the GCP Batch runner and skill2env) run in one as well; `test_no_async_function_parses_compose_on_the_loop` holds every async function in ge-core, the API, the worker and the CLI to that, except the one-shot `ge_api.cli._main`. Task containers may request `NET_ADMIN`; dedicated verifier environments may also set boolean `privileged`, `cgroup: host`, and validated stack `ulimits`, for both source builds and prebuilt images. Harbor's resolved verifier definition determines that role; a shared verifier or fallback to the agent environment does not grant full verifier privileges. Environments with any allowlist or no-network baseline or phase refuse `NET_ADMIN` in services sharing Harbor's firewall namespace (including named-network `main` and transitive service joins), and refuse `privileged: true` anywhere in loaded authored Compose because host authority can change that firewall. Helpers in their own network namespace may retain `NET_ADMIN`; wholly public environments retain the relaxed permissions, and cgroup/stack settings remain permitted. Other parser, path, and network restrictions still apply, and the canonical importer reports refusals as `task_compose_refused` with the task, file, and reason.
- **Legacy import compatibility (2026-10-28)**: the directory importer validates declared runtime images through the same bundle parser before reporting `verified` or `already_indexed`; a refused Compose file produces the existing `unparseable` outcome before task or image writes, while a compatible unchanged task still repairs its image links.

## Canonical Seam Contract: `harbor-dataset-manifest.v1.json`

The seam between Conversion and Import is strictly mediated by the v1 manifest schema defined in [harbor-dataset-manifest-v1.md](../schemas/harbor-dataset-manifest-v1.md).

The manifest is one closed JSON document (`HarborDatasetManifestV1`, `services/api/src/ge_api/services/harbor_dataset_import.py`). Its top-level keys are `format_version` (`ge.harbor-dataset-manifest/v1`), `dataset`, `converter`, `harbor`, `provenance`, `tasks`, `apps`, `objects` and `conversion_failures`. Every field is defined in the schema note above.

## Private App and BYO-MCP Ringfencing

To support novel benchmark environments containing custom Model Context Protocol (MCP) servers or bespoke applications without compromising security:

1. **Automatic Ringfencing**: Any application or MCP server discovered during dataset conversion that does not match a verified platform catalog entry is registered with `visibility = "private"`.
2. **Dataset-Scoped Access**: Private apps are strictly scoped to trials executing tasks from the originating dataset.
3. **Promotion Workflow**: Private apps cannot be shared across datasets or selected in the authoring UI until an administrator promotes them through the security review gate.

## Operational & Reliability Invariants

1. **Zero Database Polling for Conversion**: Conversion tasks execute as stateful Temporal workflows; a conversion holds no database connection while it runs. Activities open a short session to read or update the pipeline run's state. The publish activity also opens short sessions to load the requesting `User` and to read the import attempts (`read_import_attempts`), and the publisher writes in its own transaction.
2. **Strict Idempotency**: Re-importing a manifest whose digest matches the stored publication for the same dataset name, version and source revision returns an import report with status `duplicate` and writes no dataset or task rows, only the attempt receipt (`record_terminal`); the preflight detects it before any upload, and the locked re-check inside the publish transaction repeats the test.
3. **Replay Reproducibility**: Because all bundle files and layered manifests reside in CAS, any historical task state can be reconstructed bit-for-bit without querying the original upstream data source.
