---
type: schema
title: "Schema: Harbor Dataset Manifest v1 Specification"
description: "Fields of harbor-dataset-manifest.v1.json as HarborDatasetManifestV1 validates them at dataset import."
resource: "services/api/src/ge_api/services/harbor_dataset_import.py"
tags:
  - schema
  - dataset-manifest
  - pydantic
  - cas
  - conversion-seam
timestamp: "2026-10-03T03:46:52Z"
status: stable
sources:
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
verified:
  by: "claude/fold-docs-into-okf"
  at: "2026-10-03T18:32:42Z"
  method: "Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: Bridge-safe task Compose (PR 659, 2026-10-03): the Task record section says Compose is checked from the bundle, not the manifest; read against _validate_task_snapshot in services/api/src/ge_api/services/harbor_dataset_import.py (HarborDatasetManifestV1 itself is unchanged by PR 659)."
  details: "Docs folded into okf (2026-10-03): the frontmatter no longer names docs/adr/0001-dataset-conversion-import-boundary.md as a source, deleted with the docs/ tree. Body unchanged. Earlier: OKF sweep (2026-10-02): read against services/api/src/ge_api/services/harbor_dataset_import.py. Earlier: automated-schema-check OKF sweep (2026-10-02): replaced the invented JSON schema with the fields of HarborDatasetManifestV1 and its nested records."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
supersedes: []
covers:
  - "services/api/src/ge_api/services/harbor_dataset_import_sparse.py"
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/adr/0001-dataset-conversion-import-boundary.md"
---

# Schema: Harbor Dataset Manifest v1 Specification

## Contract Scope and Seam Definition

The file `harbor-dataset-manifest.v1.json` is the contract between dataset conversion and the API's dataset import. `HarborDatasetManifestV1` in `services/api/src/ge_api/services/harbor_dataset_import.py` is the schema. Every model is closed: unknown fields are refused, and types are strict.

A registered import can reuse a pinned predecessor when both verified inventories agree on an object's SHA-256, size and kind. Current authenticated task layers bind carried blobs to paths and modes. Sparse publication requires an app-free target and verifies carried digests against the store. Publication retains every V1 field and object declaration. GCS generation proofs live in Postgres alongside the publication flow.

Recovery of the same registered GCS manifest uses the existing V1 object
list and authenticated layer entries. The worker can carry any verified
digest in that inventory, including loose blobs and archives. A missing
digest still requires its retained envelope object. Registered GCS transfers
stage each outstanding digest on demand after validation. App-bearing runs
retain full tree validation. No new V1 fields apply.

## Top-level fields

| Field | Content |
|---|---|
| `format_version` | The literal `ge.harbor-dataset-manifest/v1`. |
| `dataset` | `name`, `version`, `title`, `description`, `domain`, `category`, and `source_revision` (`kind` is `git_commit`, `release`, `sha256` or `opaque`, plus `value`). |
| `converter` | `name`, `version`, `source_commit` (40-hex or null) and `mapping_digest`. |
| `harbor` | `version` and `source_commit`. |
| `provenance` | `upstream` (https or urn), `license_expression`, `license_source`, `source_digest`, `source_published_at`, optional `source_published_at_source` (`https://` or `urn:`) and `source_published_at_kind` (`manual_verified`, `paper_publication`, `upstream_release`, `upstream_repo_created`, or `harbor_hub_fallback`; omitted from canonical JSON when null), `notices`. When a republished manifest omits `source_published_at`, `PostgresDatasetPublisher._publish_locked` inherits the earliest non-null `source_published_at` and its provenance from sibling publications of the same dataset name (`_resolve_source_published_at`). |
| `tasks` | A list of task records. |
| `apps` | A list of app records. |
| `objects` | A list of stored objects: `digest`, `size_bytes`, `content_type`, and `kind` (`blob`, `layered_manifest`, `archive`, `evidence` or `diagnostic`). |
| `conversion_failures` | A list of `source_task_id`, `category` (a fixed set such as `converter_crash` or `unknown_license_or_provenance`) and `diagnostic_digest`. |

A digest is `sha256:` followed by 64 lowercase hex characters.

## Task record

Each task carries `ordinal`, `source_task_id`, `harbor_name`, `bundle_path`, `bundle_digest`, `bundle_manifest_digest` and `app_identities`. It also carries four nested records:

- `resources`: `file_count`, `logical_bytes`, `max_file_bytes`.
- `conversion`: `status` is `converted`, plus `source_record_digest`.
- `validation`: `status` is `passed`, plus `validator`, `validator_version` and `evidence_digest`.
- `topology`: `step_count`, `verifier_environment_mode` (`separate` or `shared`), `environment_type` (`docker` or `non_docker`), `criterion_count`, `dimensions`.

The record has no Compose field. The importer reads each task bundle's Compose files itself and refuses the import with `task_compose_refused`, naming the task, the file and the reason, when the runtime would refuse one.

## App record

An app has `identity`, `slug`, `version`, a `component` (`path`, `digest`, `layer_manifest_digest`, `resources`, `kind` is `catalog_app`) and a `definition`. The definition holds the source repository (https) and commit, license, transport (`stdio`, `sse` or `streamable-http`), `command`, `args`, `url`, `image_ref`, `install_lines`, `tools`, `credentials`, and the state fields (`is_stateful`, `seed_data_digest`, `state_dump_command`, `state_dump_path`). A stateful app must name both dump fields, and a non-stdio app must use a local http URL.
