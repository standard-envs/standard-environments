---
type: dataset
title: "APEX Benchmark Adapter and Conversion Specification"
description: "Technical specification for the APEX benchmark source adapter, world data sharing, and conversion failure handling."
resource: ".notes/planning/conversion_failures.jsonl"
tags:
  - dataset
  - apex
  - adapter
  - conversion
  - world-data
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "docs/adr/0001-dataset-conversion-import-boundary.md"
  - ".notes/planning/DATASET_HARBOR_INVENTORY_ANSWERS.md"
  - ".notes/tickets/PROGRESS.md"
  - ".notes/planning/conversion_failures.jsonl"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/datasets/harbor-task-shape.md"
  - "okf/datasets/benchmark-suites.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
supersedes: []
---

# APEX Benchmark Adapter and Conversion Specification

## Overview and Adapter Role

The APEX adapter (`packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py`) converts native APEX benchmark task definitions into canonical, self-contained Harbor task bundles compatible with the two-VM GCP Batch execution engine.

## Conversion Pipeline Details

1. **Source Loading**: The adapter loads native task descriptors from APEX JSON datasets.
2. **Task Directory Generation**:
   - Compiles `instruction.md` from scenario descriptions and agent objectives.
   - Generates `task.toml` declaring resource constraints, timeout, and verifier mode (`environment_mode = "separate"`).
   - Generates `environment/Dockerfile` bundling the relevant MCP servers (e.g. SQLite, filesystem).
   - Translates APEX evaluation criteria into `tests/rubric/rubric.toml` and `tests/test.sh`.
3. **World Data Optimization**:
   - Shared data files (e.g. large SQLite databases, document templates) are hashed into CAS blobs.
   - Tasks reference shared blob layers rather than duplicating gigabytes of sample data across 480 directories.

## Error Handling & Failure Quarantine (`conversion_failures.jsonl`)

Tasks that cannot be converted automatically (e.g., missing dependencies, unparseable evaluation rubrics, or circular references) are quarantined into `.notes/planning/conversion_failures.jsonl`:

```json
{
  "task_id": "apex-office-392",
  "reason": "MISSING_RUBRIC_SPEC",
  "details": "Native task descriptor lacks criteria assertion block",
  "timestamp": "2026-08-28T14:22:00Z"
}
```

Quarantining ensures that conversion of valid tasks proceeds without interruption while providing an actionable log for manual curation.
