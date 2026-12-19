---
type: dataset
title: "Supported Benchmark Suites and Corpus Inventory"
description: "What the dataset inventory records per task, task counts and conversion state for a sample of its datasets, and the task checks the dataset manifest enforces."
tags:
  - dataset
  - benchmarks
  - apex-agents
  - inventory
  - manifest
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/harbor_dataset_import.py"
verified:
  by: "claude-opus-5-5"
  at: "2026-10-03T09:38:51Z"
  method: "Bridge-safe task Compose (PR 659, 2026-10-03): the Task Checks section names the task_compose_refused refusal; read against _validate_task_snapshot and _Refusal in services/api/src/ge_api/services/harbor_dataset_import.py; test_task_compose_admission.py green."
  details: "Earlier: OKF sweep (2026-10-02): counted .notes/planning/dataset_inventory.jsonl rows per dataset and read HarborDatasetManifestV1 and the task checks in services/api/src/ge_api/services/harbor_dataset_import.py. Review fix (2026-10-03): counted conversion_status over the dataset inventory file (16,597 converted_unvalidated, 2,790 partially_blocked, 1,351 conversion_in_progress, 810 validated). Earlier: automated-schema-check OKF sweep (2026-10-02): replaced the invented suite list and completeness guarantees with inventory-derived counts and the manifest task checks. Review fix (2026-10-03): the overview calls the rows inventoried tasks and gives the count per conversion_status."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/datasets/harbor-task-shape.md"
  - "okf/architectures/harbor-harness-matrix.md"
depends_on: []
implements: []
supersedes: []
---

# Supported Benchmark Suites and Corpus Inventory

## Training data downloads

On a published suite, a signed-in user with write access can export their own graded trials from the benchmark menu or the selection toolbar. The drawer accepts reviewed travel planning and CSV line count versions only. It lists missing evidence, unsupported versions and excluded attempts by reason. Users must leave out held-out tasks and confirm training rights. Downloads recheck access and grades before saving SFT or DPO JSONL. [ADR-0069](../adrs/adr-0069-benchmark-training-export.md) covers pairing, masking and validation families.

## Corpus Overview

`.notes/planning/dataset_inventory.jsonl` holds one JSON row per inventoried task: 21,548 rows across 36 datasets. By `conversion_status`, 16,597 are `converted_unvalidated`, 2,790 `partially_blocked`, 1,351 `conversion_in_progress` and 810 `validated`. Each row names its `dataset`, `task_id`, `conversion_status`, `catalog_readiness`, `validation_status` and `verifier_type`, plus `criteria_count`, `dimensions`, `apps`, `environment_image` and `has_solution`. Counts below are rows per dataset in that file. The inventory carries no total-task or subset field.

## Datasets in the Inventory

| Dataset | Tasks | `conversion_status` | `catalog_readiness` |
|---------|-------|---------------------|---------------------|
| `healthbench` | 5000 | `converted_unvalidated` | `generated` |
| `enterpriseops` | 2560 | `partially_blocked` | `blocked` |
| `apex-agents` | 480 | `converted_unvalidated` | `generated` |
| `scipredict-bk` | 405 | `validated` | `benchmark-faithful` |
| `scipredict-nbk` | 405 | `validated` | `benchmark-faithful` |
| `gdpval` | 220 | `converted_unvalidated` | `generated` |
| `fortress-adversarial` | 500 | `conversion_in_progress` | `NOT IN CATALOG` |
| `fortress-benign` | 500 | `conversion_in_progress` | `NOT IN CATALOG` |

Each dataset above has `docker` environments. All but `enterpriseops` declare a `separate` verifier; `enterpriseops` declares none and takes the Harbor default (shared). The `gdpval` tasks carry 10,980 criteria in total and `healthbench` tasks carry 62,305. The other 28 datasets are in the inventory file.

## Task Checks in the Dataset Manifest

`HarborDatasetManifestV1` (`format_version` `ge.harbor-dataset-manifest/v1`) lists apps, conversion failures, the converter, the dataset, the Harbor version, objects, provenance and tasks. See `okf/schemas/harbor-dataset-manifest-v1.md`. The importer in `harbor_dataset_import.py` refuses a manifest with `manifest_schema_invalid` when:
1. A task's `ordinal` differs from its 0-based position in `tasks`, which keeps task order stable.
2. A `source_task_id`, `harbor_name` or `bundle_path` repeats.
3. A task's `app_identities` or `topology.dimensions` is unsorted or repeats, or an app identity is missing from `apps`.

Registered imports with a verified predecessor can reuse unchanged objects while publishing the complete manifest and its original task order. Validation and staging for this path live in `harbor_dataset_import_sparse.py`. Sparse entry refuses a target that declares apps, and the registered resolver routes app-bearing imports through full validation. The importer owns shared admission and snapshot cleanup.

The manifest has no task-count field.

The importer also parses each task's bundle the way publish does (`parse_bundle` in `_validate_task_snapshot`). A task whose Compose file the runtime would refuse fails the import with `task_compose_refused`, and the diagnostic names the task, the file and the reason.
