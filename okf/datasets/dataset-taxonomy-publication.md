---
type: dataset
title: "Dataset Taxonomy and Publication Pipeline"
description: "Classification taxonomy, publication lifecycle, and Beast-native ingestion pipeline for benchmark datasets."
resource: "services/api/src/ge_api/routers/datasets.py"
tags:
  - dataset
  - taxonomy
  - publication
  - beast-native
  - catalog
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/planning/117-beast-native-publish-spec.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - ".notes/planning/117-dataset-import-admin-ui-plan.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/datasets/benchmark-suites.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
supersedes:
  - ".notes/planning/117-beast-native-publish-spec.md"
---

# Dataset Taxonomy and Publication Pipeline

## Domain Classification Taxonomy

Benchmark datasets in `general-environments` are classified into standardized evaluation domains, facilitating targeted agent capability assessments:

1. **Software Engineering (SWE)**: Code editing, bug fixing, test suite generation, repository navigation (e.g. SWE-bench, APEX SWE tasks).
2. **Office Productivity & Multi-Tool**: Spreadsheet calculations, document processing, database queries, email automation (e.g. APEX Agents).
3. **Web & Browser Automation**: DOM interaction, multi-page workflows, visual element selection (e.g. WebArena, AgencyBench).
4. **Data Science & Analytics**: Exploratory data analysis, machine learning model training, chart generation (e.g. DS-Bench).
5. **Operating System & Terminal**: Linux sysadmin tasks, package compilation, configuration debugging.

## Beast-Native Publication Pipeline

The publication pipeline transforms raw local benchmark directories into published catalog entries on the central platform:

```
[ Beast Build Server ]
        |
        v  (1. Run Dataset Adapter)
[ Local Harbor Tasks ] ---> (2. Validate task.toml & Schemas)
        |
        v  (3. Upload Blobs to CAS)
[ GCS Content-Addressed Storage ]
        |
        v  (4. Emit harbor-dataset-manifest.v1.json)
[ Signed Dataset Manifest ]
        |
        v  (5. HTTP POST /api/v1/datasets/import)
[ General Environments API ] ---> (6. Atomic Transaction) ---> [ PostgreSQL Database ]
```

## Lifecycle States of a Dataset

- **`draft`**: In conversion or undergoing initial test solving on Beast.
- **`published`**: Verified, imported into Postgres, and available for execution across all worker pools.
- **`deprecated`**: Retained for historical trial re-evaluation; hidden from the primary catalog.
- **`archived`**: Storage tier demoted to cold archive.
