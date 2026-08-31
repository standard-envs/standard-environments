---
type: dataset
title: "Supported Benchmark Suites and Corpus Inventory"
description: "Inventory, evaluation rubrics, task distribution, and completeness requirements for supported benchmark suites."
resource: ".notes/planning/dataset_inventory.jsonl"
tags:
  - dataset
  - benchmarks
  - apex-agents
  - agencybench
  - ace-food
  - swe-bench
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/planning/DATASET_HARBOR_INVENTORY_ANSWERS.md"
  - ".notes/tickets/functional/README.md"
  - ".notes/tickets/PROGRESS.md"
  - ".notes/planning/dataset_inventory.jsonl"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/datasets/harbor-task-shape.md"
  - "okf/datasets/apex-adapter.md"
  - "okf/architectures/harbor-harness-matrix.md"
depends_on: []
implements: []
supersedes:
  - ".notes/planning/DATASET_HARBOR_INVENTORY_ANSWERS.md"
---

# Supported Benchmark Suites and Corpus Inventory

## Corpus Overview

`general-environments` supports a comprehensive portfolio of production AI benchmark suites. The canonical inventory is indexed via `.notes/planning/dataset_inventory.jsonl` and continuously verified for completeness.

## Supported Benchmark Suites

### 1. `apex-agents` (480 Canonical Tasks)
- **Domain**: Complex multi-step office productivity, database analysis, calendar/email workflows, and spreadsheet operations.
- **Evaluation Mechanism**: Deterministic state assertions combined with RewardKit structured rubric judges.
- **Environment**: Multi-MCP server environments (e.g. SQLite MCP, filesystem MCP, Google Calendar/Sheets mock MCPs).

### 2. `agencybench` (Digital Agency Tasks)
- **Domain**: Creative agency operations, campaign brief execution, client asset assembly, copy revision.
- **Evaluation Mechanism**: Artifact existence, content keyword analysis, and LLM rubric grading.

### 3. `ace-food` (Logistics & Operations)
- **Domain**: Restaurant inventory reconciliation, recipe costing, supply order validation.
- **Evaluation Mechanism**: SQL queries, tabular data comparisons.

### 4. `swe-bench` (Software Bug Repair)
- **Domain**: Real-world GitHub issues from popular Python repositories.
- **Evaluation Mechanism**: Unit test patch execution (`git apply`, `pytest -k`).

## Benchmark Completeness Guarantees (Ticket 157)

To prevent truncated imports or incomplete benchmark sets:
1. **Total Task Count Assertions**: Every dataset manifest includes an exact integer `total_tasks`. The import module rejects partial manifests unless an explicit `subset` flag is provided.
2. **Deterministic Task Ordering**: Tasks are indexed with stable 0-based ordinals, ensuring repeatable batch evaluation runs.
