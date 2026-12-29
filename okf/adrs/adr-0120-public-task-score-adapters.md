---
type: adr
title: "ADR-0120: Normalize public task scores before import"
description: "Define deterministic per-task score and measured runtime snapshots from public leaderboard files."
status: stable
timestamp: "2026-12-29"
tags: [adr, catalog, score, runtime]
resource: "services/api/src/ge_api/services/public_score_adapters.py"
covers:
  - "services/api/src/ge_api/services/public_score_adapters.py"
  - "services/api/tests/test_public_score_adapters.py"
related:
  - "okf/adrs/adr-0119-ranked-dual-tantivy-search.md"
  - "okf/architectures/task-metadata-documents.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1350"
---

# ADR-0120: Normalize public task scores before import

[STA-1350](https://linear.app/standard-environments/issue/STA-1350) needs
task scores and measured durations from public evaluations. The adapter
registry accepts local leaderboard files and explicit benchmark, source URL,
revision and score-unit provenance. The import caller owns source selection,
retrieval, canonical task matching and storage.

The `hf_github_per_task` adapter takes field mappings for JSON, JSONL, CSV,
TSV and Parquet. A mapping can select a JSON array, include rows with named
eligibility values, and identify a measured duration column and unit.
`harbor_parity` also reads Harbor trial results and job directories. It uses
explicit model and task mappings for legacy job reward buckets because trial
aliases can shorten task names. A false `reward_valid` marker on a Harbor
trial or its verifier excludes the observation.

The shared normalizer rejects nonfinite and out-of-range scores and scales
the source bounds to [0, 1]. It averages observations within each task and
model before computing the task's score statistics over distinct models.
The per-model score map is read-only so its scores stay consistent with
those statistics. With the default [0, 1] scale, binary and pass-rate
sources can supply boolean cells in structured and delimited formats.
Use `pass_rate` when combining binary attempts into a fraction. A task with
one scored model has a model count of one. The summary counts single-model
and multi-model tasks separately, along with filtered and unscored inputs.

The runtime value is the median of positive observed durations in seconds.
Native Harbor results use the agent execution timestamps. Mapped inputs
use the supplied duration field and unit. Absent and zero observations
leave runtime unknown when there are no positive measurements. Declared
timeouts are separate from measured observations.
