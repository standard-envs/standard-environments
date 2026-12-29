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
  - "services/api/src/ge_api/services/public_score_registry.py"
  - "services/api/tests/test_public_score_registry.py"
  - "services/api/src/ge_api/services/public_score_extract.py"
  - "services/api/src/ge_api/cli.py"
  - "services/api/src/ge_api/docs_seed/settings-admin.json"
  - "services/api/tests/test_public_score_extraction.py"
  - "services/api/migrations/versions/20261229_public_score_storage.py"
  - "services/api/src/ge_api/db/tables/public_scores.py"
  - "services/api/tests/test_public_score_storage.py"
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
eligibility values, prepend a literal `task_id_prefix` to valid string task IDs,
and identify a measured duration column and unit.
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

## Source registry and local extraction

The checked-in source registry contains general benchmarks. It requires an
HTTPS URL with the exact commit in its path and rejects duplicate benchmark
IDs. Source specs and the decoder share the adapter's option validation.

Run `ge-ingest public-scores sources` to list the registered IDs, source URLs,
revisions and artifact paths. Download the artifact from the pinned URL and
pass its local path to `ge-ingest public-scores extract BENCHMARK --input PATH
--output PATH`. Add `--report-json PATH` to save the coverage report printed
by the command. Use separate paths for the input, JSONL and report. The command
exits before the CLI starts its database-backed commands.

The output contains one JSON object per scored task in task-name order. Each
object has `schema_version: 1`, the source and score fields, and the measured
runtime fields. The JSON coverage report has the same version and source
provenance. Both outputs have stable key order and UTF-8 encoding. The
extractor validates and renders them. The operator CLI stages each requested
file before replacing any destination. The command reports CSV and TSV reader
errors as extraction errors. Each replacement retains the read, write and
execute mode bits of an existing regular file.

HumanEvalFix supplies one native Harbor trial with measured agent execution.
AppSci scores use the published valid-trial status and leave task runtime
unknown. Robo-SWE uses the complete-cycle resolved outcomes and measured
`trial_seconds`. The same model ID groups that model's effort profiles.

Five more general single-file sources are registered from full pinned
artifacts:

- `bigcodebench-hard` uses the Harbor summary JSON at the same revision as
  HumanEvalFix, mapping `codex__bigcodebench_hard_complete` to
  `openai/gpt-5-mini-2025-08-07` (per upstream `config.yaml`) and all 145 trial
  aliases explicitly, with no agent timing.
- `cad-silent-failure-bench` filters `primary_population.jsonl` to
  `condition = "tool_use"` (matching `cad-measure` feedback) and uses `passed`
  as `pass_rate` with no runtime column; `task_id` matches `source_task_id`
  casing (`T1-bushing`).
- `distdebug-bench` reads `data/attempts.parquet` using `block_coverage`
  (`normalized_0_1`), `config` as the model key (keeping harness runs
  separate), and measured `duration_seconds`.
- `otel-bench` reads `benchmark-results/otel/results.json` using `Reward` as
  `pass_rate`. Its nanosecond `Duration` column is omitted until a database
  migration widens the `runtime_unit` check constraint beyond `milliseconds`,
  `seconds`, `minutes` and `hours`. Eight upstream task names outside the 26
  canonical tasks are left for canonical task matching to ignore.
- `webarena-pro` reads `metadata/selected.jsonl` for the single-model test
  split (`openai/gpt-6.2-astra`), prepending `test-` via `task_id_prefix` to
  match `source_task_id` and keeping partial `reward` values as
  `normalized_0_1`. All 300 rows have boolean `selected = true` and
  `valid_grade = true`, so no eligibility filter is needed. No numeric runtime
  column is published.

`goldibench` (`episodes_paper.parquet`) is skipped: its `task_id` values
(`b000`, ...) collide across apps and levels against canonical IDs
(`b1-blender-b000-L1`, ...), program-channel rows lack `seconds` while GUI
rows are deferred, and single-column `eligibility_col` cannot jointly filter
`channel` and `condition`.

## Snapshot identity and search metrics

`task_public_score_snapshots` pins the task ID and digest and keeps the
upstream benchmark and task name. Its key combines task ID and benchmark
with source adapter, URL and revision. `benchmark_public_score_snapshots`
uses the canonical publication ID and split name with the same source key.
An empty split name denotes a total.

Both tables check the model count and named extrema against the JSON score
map. The adapter computes the mean and median. A measured runtime requires
positive finite seconds, a source field and its original unit.

`task_search_metrics` and `benchmark_search_metrics` store separate `public`
and `signed_in` rows per task version or publication. A runtime-only row
has zero models, null scores and no empirical difficulty band. Benchmark
metrics also record the scored and total task counts.
