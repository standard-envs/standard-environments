---
type: schema
title: "Schema: Harbor Dataset Manifest v1 Specification"
description: "Formal JSON schema specification for harbor-dataset-manifest.v1.json, defining the content-addressed conversion and import seam."
resource: "packages/ge-core/src/ge_core/dataset_pipeline.py"
tags:
  - schema
  - dataset-manifest
  - json-schema
  - cas
  - conversion-seam
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/planning/task-store-architecture.md"
  - "docs/adr/0001-dataset-conversion-import-boundary.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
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
supersedes:
  - ".notes/planning/task-store-architecture.md"
---

# Schema: Harbor Dataset Manifest v1 Specification

## Contract Scope and Seam Definition

The `harbor-dataset-manifest.v1.json` schema defines the formal contract bridging the asynchronous Dataset Conversion module and the synchronous PostgreSQL Dataset Import module.

## JSON Schema Definition (Draft 2020-12)

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://general-environments.dev/schemas/harbor-dataset-manifest.v1.json",
  "title": "HarborDatasetManifestV1",
  "type": "object",
  "required": [
    "manifest_version",
    "dataset_id",
    "version",
    "source_revision",
    "converter",
    "tasks",
    "validation_summary"
  ],
  "properties": {
    "manifest_version": {
      "type": "string",
      "const": "v1"
    },
    "dataset_id": {
      "type": "string",
      "pattern": "^[a-z0-9-]+$"
    },
    "version": {
      "type": "string",
      "pattern": "^\\d+\\.\\d+\\.\\d+$"
    },
    "source_revision": {
      "type": "object",
      "required": ["repo_url", "commit", "tree_digest"],
      "properties": {
        "repo_url": { "type": "string", "format": "uri" },
        "commit": { "type": "string", "pattern": "^[a-f0-9]{40}$" },
        "subpath": { "type": "string" },
        "tree_digest": { "type": "string", "pattern": "^sha256:[a-f0-9]{64}$" }
      }
    },
    "converter": {
      "type": "object",
      "required": ["name", "version"],
      "properties": {
        "name": { "type": "string" },
        "version": { "type": "string" }
      }
    },
    "tasks": {
      "type": "array",
      "minItems": 1,
      "items": {
        "type": "object",
        "required": [
          "ordinal",
          "source_task_id",
          "harbor_name",
          "bundle_digest",
          "bundle_manifest_digest",
          "app_identities"
        ],
        "properties": {
          "ordinal": { "type": "integer", "minimum": 0 },
          "source_task_id": { "type": "string" },
          "harbor_name": { "type": "string" },
          "bundle_digest": { "type": "string", "pattern": "^sha256:[a-f0-9]{64}$" },
          "bundle_manifest_digest": { "type": "string", "pattern": "^sha256:[a-f0-9]{64}$" },
          "app_identities": {
            "type": "array",
            "items": { "type": "string" }
          }
        }
      }
    },
    "validation_summary": {
      "type": "object",
      "required": ["total_tasks", "valid_tasks", "quarantined_tasks", "all_digests_present_in_cas"],
      "properties": {
        "total_tasks": { "type": "integer" },
        "valid_tasks": { "type": "integer" },
        "quarantined_tasks": { "type": "integer" },
        "all_digests_present_in_cas": { "type": "boolean" }
      }
    }
  }
}
```
