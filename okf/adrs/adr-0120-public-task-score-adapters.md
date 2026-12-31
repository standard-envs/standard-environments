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
  - "services/api/src/ge_api/services/tau_task_ids.py"
  - "services/api/tests/test_public_score_registry.py"
  - "services/api/src/ge_api/services/public_score_extract.py"
  - "services/api/src/ge_api/cli.py"
  - "services/api/src/ge_api/docs_seed/settings-admin.json"
  - "services/api/tests/test_public_score_extraction.py"
  - "services/api/migrations/versions/20261229_public_score_storage.py"
  - "services/api/migrations/versions/20261229_public_score_nanoseconds.py"
  - "services/api/src/ge_api/db/tables/public_scores.py"
  - "services/api/tests/test_public_score_storage.py"
  - "services/api/src/ge_api/services/search_metrics_rollup.py"
  - "services/api/tests/test_search_metrics_rollup.py"
  - "services/api/src/ge_api/services/public_score_import.py"
  - "services/api/tests/test_public_score_import.py"
  - "services/api/src/ge_api/services/benchmark_public_scores.py"
  - "services/api/tests/test_benchmark_public_scores.py"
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
eligibility values (and optional `extra_eligibility` `(column, values)` pairs
matching exact strings or booleans), and transform a valid string task id in a
fixed order:
prepend a literal `task_id_prefix`, replace it through `task_id_map` (keyed by
the id joined with `task_id_from_col` when that column is set, passing an
absent key through unchanged), collapse runs of non-alphanumeric characters to
`-` and trim edge hyphens with `task_id_slugify`, then fold it with
`task_id_lowercase`. It can
match files inside a directory with a relative POSIX `file_glob`,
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
unknown. Its `Task` display label joined with the `User` column maps the 7
`L3` rows to canonical slugs (`Airline|L3` to `airline_rebooking-l3` and the
6 others); a row at another level keeps its display label.
Robo-SWE uses the complete-cycle resolved outcomes and measured
`trial_seconds`. The same model ID groups that model's effort profiles.

Five more general single-file sources are registered from full pinned
artifacts:

- `bigcodebench-hard` uses the Harbor summary JSON at the same revision as
  HumanEvalFix, mapping `codex__bigcodebench_hard_complete` to
  `openai/gpt-5-mini-2025-08-07` (per upstream `config.yaml`) and all 145 trial
  aliases explicitly, with no agent timing.
- `cad-silent-failure-bench` filters `primary_population.jsonl` to
  `condition = "tool_use"` (matching `cad-measure` feedback) and uses `passed`
  as `pass_rate` with no runtime column; `task_id_lowercase` folds the
  uppercase tier prefix (`T1-bushing` becomes `t1-bushing`).
- `distdebug-bench` reads `data/attempts.parquet` using `block_coverage`
  (`normalized_0_1`), `config` as the model key (keeping harness runs
  separate), and measured `duration_seconds`.
- `otel-bench` reads `benchmark-results/otel/results.json` using `Reward` as
  `pass_rate`. The adapter converts positive `Duration` values on scored rows
  from nanoseconds to seconds before taking the per-task median. For upstream
  tasks outside the canonical publication, see [snapshot import](#idempotent-snapshot-import).
- `webarena-pro` reads `metadata/selected.jsonl` for the single-model test
  split (`openai/gpt-6.2-astra`), prepending `test-` via `task_id_prefix` to
  match `source_task_id` and keeping partial `reward` values as
  `normalized_0_1`. All 300 rows have boolean `selected = true` and
  `valid_grade = true`, so no eligibility filter is needed. No numeric runtime
  column is published.

`whatworkedbench` reads `results/agent_results.json` and selects the
`job_id` values for the eight-measurement budget. It averages
`score.effect_recovery` by `instance` and `model`, including published
zeros for failed submissions. The artifact covers six of 36 workflows.

Two more general single-file sources are registered from full pinned artifacts:

- `automationbench` reads `data/tasks_all.csv`
  (`4dcfa213b64b1f73a83f25a89aac238cbe431614`, 2,400 rows, 600 tasks x 4 model
  keys: `base`, `gemma`, `opera`, `opsi`) using strict binary `passed`
  (`binary_pass`), measured `model_time_s` in seconds, and
  `task_id_slugify=True` with `task_id_lowercase=True` (600/600 exact match).
- `deepsearchqa` reads `results.jsonl`
  (`1a01f157ada5b267cdaa50e134ac936b3ebb13de`, 2,700 total rows, 2,531
  `completed` with `gradable = true`, 169 excluded: 158 non-completed and 11
  ungradable completed rows across `dsqa-110`, `dsqa-132`, `dsqa-707`, and
  `dsqa-892`), mapping `deepsearchqa-0..899` to `dsqa-000..899` (888/900 Dev
  tasks), using `score` (`normalized_0_1`) for single model
  `minimax/minimax-m3` and `durationMs` in milliseconds.

### Trajectories and Harbor jobs

`tau2-bench-v2` and `tau3-bench` use the same observations from the root
`*.jsonl` files of `AgentSuite/tau2-bench-trajectories` at
`07264f1d253a618fc20966670eddc44246212916`. A source with a file glob
can use `.` as its artifact hint for the repository root. The adapter reads
`eval_result.score` as a pass rate by `model_path` and measures runtime
from `meta.duration_seconds`. Twenty of 30 model files include `meta.task_id`.
The other ten omit it, so `skip_missing_task_id` excludes their rows.

The field map joins the raw task ID to the domain in `task_name` for
`task_id_slug`. The tau mapper accepts airline, retail and telecom. It
lowercases the domain and ID, replaces runs outside `a-z0-9` with hyphens
and trims edge hyphens. For slugs longer than 96 characters it takes the
first 86, strips trailing hyphens and appends a hyphen and the first eight
hex digits of the raw ID's SHA-1. The 278 matched tasks exclude the 97
banking tasks. The two publications have distinct task UUIDs and digests.

Three sources use `agent_execution` timing from `harborframework/parity-experiments`
at `9e2aebde419579e58d7183136184b0071faac3a3`. Native trials apply
`task_by_trial` to the recorded task name and keep unmapped names.

- `vals-ai/finance-agent-benchmark` reads `trial1`, mapping
  `financeagent-0..49` to `0..49` for 50 of 50 tasks.
- `PatrickHua/ResearchCodeBench` sets `nested_jobs` to read
  `*/*/result.json` under `adapters/research-code-bench/harbor_parity`.
  Six jobs cover 191 of 212 tasks. Repeated trials average per task and model.
- `openai/simpleqa` reads `simpleqa-parity-claude-opus4-6-trial1`, mapping
  `simpleqa-0..49` to `simpleqa-0000..0049` for 50 of 4,326 tasks.

`goldibench` (`episodes_paper.parquet`) is skipped: its `task_id` values
(`b000`, ...) collide across apps and levels against canonical IDs
(`b1-blender-b000-L1`, ...), program-channel rows lack `seconds` while GUI
rows are deferred, and single-column `eligibility_col` cannot jointly filter
`channel` and `condition`.

### Multi-file general sources

For directory input, `hf_github_per_task` accepts a relative POSIX pattern
or a nonempty tuple of patterns in `file_glob`. It rejects blank, NUL,
absolute, backslash or `..` patterns. It reads each matching regular file
path once in sorted relative POSIX order, rejects matched
symlinks resolving outside the directory (including broken symlinks), and fails
if no regular files match. Single-file `--input` paths read the file directly.

Two verified multi-file general Parquet sources are registered:

- `longtail-swe` reads `data/*.parquet` (11 files, 6,666 rows, 202/202 exact
  `instance_id` match to the `hard` split) using `agent_config_id` (avoiding
  split spellings in `model`) and `resolved` as `pass_rate` with no runtime
  column (`usage.wall_time_seconds` is nested inside the JSON string
  `trajectory`). The artifact stores saved `longtail-swe-202-v1` evaluations
  rather than the website's v1.2 regrades; 192/6,666 rows (8 tasks across 8
  models, 3 runs each) have `initial_statement_matches_release = false`, and
  `swelike__gpt-6.1-sol-high` has 4 null `resolved` rows.
- `robocode` reads `data/runs/*.parquet`, filtering `method_id` to the 4 strict
  black-box AgenticGenPlan runs (`astra`, `opus5`, `opus55`, `sol`) and
  excluding white-box `*-source`, `llmgenplan`, and `planner` (empty `model`).
  It uses `method_id` as the model key, `solve_rate` as `normalized_0_1`, and
  `gen_wall_time_s` in seconds (550/560 positive, 10 null). `task_id_map`
  appends `_generalized` to the 22 variable-object-count environments and
  leaves the 6 fixed-count environments (`balancebeam3d`, `basemotion3d`,
  `dynpusht2d`, `pushpullhook2d`, `rearrange3d`, `sweepintodrawer3d`) unchanged.

`wildbench` reads the `*.json` files under
`eval_results/v2.0625/score.v2/eval=gpt-4o-2024-05-13`. It groups
`score` by `session_id` and `model_test` and scales the 1–10 range to [0, 1].

`beyond-plain-mcp` reads `test_*_core.jsonl` and `ext2_*_s345.jsonl` in
`traces/confirmatory`. It selects `config = C` and `split = confirmatory`
and records binary `metrics.success` by `sut` for `test-s{world_seed}-{task_id}`.
The join accepts an integer (including zero) or a nonblank string without
NUL as the second column. It excludes booleans. The path `steps[].ms` sums
nonnegative step durations in milliseconds per scored trial before the
adapter takes the median of positive totals in seconds.

The task registry omits two sources that require different decoders.

- `multiverse` stores task IDs as keys under `tasks` and model names in
  `entry.model.name` outside that object. The benchmark adapter reads totals.
- `dolphinbench` (`results/<harness>/<model>/<memory>/<persona>/tests.json`):
  harness, model, memory, and persona appear only in directory path segments,
  and `tests[].id` omits the persona prefix.

## Benchmark-level leaderboard registry and extraction

When a general benchmark publishes model totals or split summaries without
per-task rows, `services/api/src/ge_api/services/benchmark_public_scores.py`
declares each reviewed artifact in `BENCHMARK_PUBLIC_SCORE_SOURCES` under
adapter ID `hf_github_benchmark` with the same HTTPS 40-hex commit-pin
invariant. Its generic readers decode Parquet (via DuckDB `/dev/fd`), CSV,
TSV, JSON, JSONL, and single- or multi-file YAML (`file_glob` over sorted
directory entries, rejecting symlinks resolving outside the directory or
broken symlinks), scaling `[0, 100]` percentages to `[0, 1]` via explicit
`ScoreScale`, trimming surrounding whitespace from model names, averaging
repeat observations per `(split_name, model)` via `mean`, and taking the
median of positive measured durations on `split_name = ""`. Blank model cells
fail closed unless a source sets `skip_blank_models = True` (counted under
`excluded_rows`).

Run `ge-ingest public-scores benchmark-sources` to list the registered
benchmark-level sources, and `ge-ingest public-scores extract-benchmark
BENCHMARK --input PATH --output PATH [--report-json PATH]` to stage
`schema_version: 1` benchmark JSONL (`split_name: ""` for benchmark totals
plus optional split rows, no `task_name`) directly consumable by
`ge-ingest public-scores import` and `ge-ingest search-metrics rollup`.

`model_key_is_row_key` reads a JSON or YAML object whose keys are model
names: each entry becomes one row carrying its key as `model`, and the flag
rejects a `records_key` or a file that is not JSON or YAML.

The benchmark registry uses these pinned artifacts.

- `facebook/BigOBench` reads `docs/data/model_results_for_leaderboard.json`
  (`bf7fc2c1e03bd1bb25cc85d15efc734f09e474b9`) with `model_key_is_row_key`,
  scaling `time.generation.pass@1` from `[0, 100]` across 20 models. The
  `time.prediction`, `time.ranking` and `space` groups stay unread, and the
  file has no duration column.

- `agentvqa` reads `docs/assets/results.csv` (`f3f353d887b1b2c5e683dd983ff2da379e3b82a7`),
  scaling `[0, 100]` `Overall` (`split_name = ""`) and five category splits
  (`egocentric_videos`, `games`, `robotics`, `spatial_planning`, `web_agents`)
  across 22 models with no runtime column.
- `aider-polyglot` reads `aider/website/_data/polyglot_leaderboard.yml`
  (`5dc9490bb35f9729ef2c95d00a19ccd30c26339c`, 69 YAML rows, 68 unique models),
  scaling `pass_rate_2` from `[0, 100]` (`pass_rate`) and recording median
  `seconds_per_case` (53.9 s). `Qwen2.5-Coder-32B-Instruct` appears twice
  (`diff` 8.0 and `whole` 16.4) and is averaged; 63 rows report
  `test_cases = 225`, five report `224`, and one reports `223`.
- `enterprise-bench-l1-l2-v2` reads the `leaderboard/entries/*.yaml` directory
  (`caaa5e633c8c2d9dfd346a339fe7f62a949754b8`), filtering `rows` to
  `status = "display"`, keying by `metadata.model_display_name` (averaging
  multi-harness entries per model), scaling `metrics.accuracy` from `[0, 100]`,
  and recording median `metrics.avg_trial_duration_sec` in seconds.
- `gaia` reads `2023/validation-00000-of-00001.parquet`
  (`b8292cc23aefaee94c94fc8ebff85ed51468c459`), which matches GE's 165-task
  `gaia/gaia` validation split (`score` multiples of `1/165`, whereas the
  301-task `test` Parquet carries 4,352 uncurated submissions). It skips the
  two blank-model rows (`skip_blank_models = True`), averages duplicate model
  submissions, and emits `split_name = ""` alongside `level1`, `level2`, and
  `level3` with no runtime column.
- `multiverse` reads `submissions/v1.1.0/*-bare.json` and divides
  `summary.Average.passed` by 400 validation tasks for each `entry.model.name`.
- `screenspot-pro` reads `results.overall.avg` from each model key in
  `results/screenspot_pro.json`.
- `swtbench` selects `table_type = "verified"` in `docs/runs.csv` and divides
  `success_rate` by 100. It averages rows with the same `model_details`
  label across methods. These labels include configuration variants.

Six general candidates were audited and skipped:

- `epoch-ai/chess-puzzles` (`epoch-research/chess-puzzles-mirror`,
  `32a4269348e7bca5515753b4ceaaf2363cbc2ef7`) publishes the task code only;
  its model scores are served by an authenticated API, not a pinned file.
- `synthdcb` (`assets/benchmark-data.js`,
  `d04a850f704f4f66dec89166c4d4ad6096bac0c5`) is a JavaScript assignment, and
  its 28 models use two different attempt totals.
- `tlaps-bench` (`data.js`, `b940d58ecdd379a612793648ae14bf0f6dca636b`) is a
  JavaScript assignment holding 3 models.
- `wildawm` (`90311639862c1e7bca62bd265583b0c412c28204`) has no leaderboard
  file in the repository.

- `navital-gym` (`docs/leaderboard.json`, `c37f8e1ef574d7f87253fc75b3b39377517d5b26`)
  publishes only per-environment splits with overlapping `support` subsets
  (`all`/`core`/`experimental`), no benchmark-total row, uneven model coverage
  across environments, inconsistent `sarvam-105b` naming, and upstream
  per-task `runs/*-full.json` files better suited to a per-task adapter.
- `tau-indian-banking` (`README.md`, `1ccb64f8a06cc3530234eb0cafe1989e2bdc1c89`)
  is a Tier 2 Markdown pipe table rather than a machine-readable data file,
  with scores scoped to one user simulator (`MiniMax-M2.7`).

## Snapshot identity and search metrics

`task_public_score_snapshots` pins the task ID and digest and keeps the
upstream benchmark and task name. Its key combines task ID and benchmark
with source adapter, URL and revision. `benchmark_public_score_snapshots`
uses the canonical publication ID and split name with the same source key.
An empty split name denotes a total.

Both tables check the model count and named extrema against the JSON score
map. The adapter computes the mean and median. A measured runtime requires
positive finite seconds, a source field and its original unit. Migration
`f61bd84092f1` adds `nanoseconds` to the accepted units alongside `milliseconds`,
`seconds`, `minutes` and `hours`. Downgrading rolls back if either snapshot
table still contains a nanosecond measurement.

`task_search_metrics` and `benchmark_search_metrics` store separate `public`
and `signed_in` rows per task version or publication. A runtime-only row
has zero models, null scores and no empirical difficulty band. Benchmark
metrics also record the scored and total task counts. Search v2 builds
(`read_search_v2_build_snapshot`, `SEARCH_V2_SCHEMA_VERSION = 3`) project
only `audience = 'public'` rows into the shared Tantivy index, while live
viewer reads select `public` or `signed_in` via
`load_task_search_metrics_for_audience` and
`load_benchmark_search_metrics_for_audience`
([catalog-search-index.md](../architectures/catalog-search-index.md#search-v2-index-pair)).

For [ranked search](../architectures/catalog-search-index.md#ranking-a-search-v2-page),
use the audience's stored task band for empirical difficulty and its
`typical_runtime_sec` for runtime bounds and facets. Fall back to the
same audience's live GE median if the task version lacks a stored duration.
Keep publication metrics separate from the task evidence used for matching.

## Idempotent snapshot import

`ge-ingest public-scores import <jsonl_path> [--apply | --dry-run] [--report <path>]`
validates `schema_version: 1` JSONL rows, resolves canonical identities, and
upserts into `task_public_score_snapshots` or `benchmark_public_score_snapshots`.
The JSONL decoder rejects repeated keys in every object, including nested model
score maps, and reports the line as invalid.
Task rows carry `task_name` and no `split_name`; benchmark rows carry `split_name`
(`""` for total) and no `task_name`. Validation rejects non-finite numbers, NUL
or unpaired surrogate characters, booleans or strings in numeric fields, invalid
URLs, partial runtime
fields, mismatched summary statistics (exact count, model names, and extrema;
mean and median within `1e-12`), and duplicate input or resolved keys.
The importer copies `per_model_scores` to a plain `dict` before JSONB binding.

Canonical resolution matches current publications (`is_current = true`) by
exact `name` first and unique basename (`name.rsplit("/", 1)[-1]`) second,
reporting `unknown_benchmark` or `ambiguous_benchmark` otherwise. Task rows
match `source_task_id` or `harbor_name` joined to `tasks` on `(task_id, digest)`
and report `unknown_task` or `ambiguous_task` when not unique.

Upserts use PostgreSQL `INSERT ... ON CONFLICT (<pk>) DO UPDATE SET ... WHERE
<non-pk columns> IS DISTINCT FROM EXCLUDED.<non-pk columns>` and update
`imported_at` only on a real change, so unchanged reimports leave stored rows
and `search_v2_revisions.content_generation` untouched. Dry-run is the default.
The CLI stages `--report` through the existing allowlisted operator helper and
exits `0` when all records settle, `1` on invalid or unmatched lines, and `2` on
argument or file errors.

## Audience-separated search metrics rollup

`services/api/src/ge_api/services/search_metrics_rollup.py` materializes
`task_search_metrics` and `benchmark_search_metrics` separately for `public`
(`run_visibility.audience_keys(None)`) and `signed_in`
(`run_visibility.account_run_keys()`). Public leaderboard snapshots feed both
audiences. Internal GE scored trials (`build_internal_ge_scores_query`) are
scoped to each audience's run keys, match pinned task versions through
`run_visibility.run_family` and `pinned_version_of`, and exclude
non-authoritative or non-`scored` outcomes, purged grading or root jobs,
`owner_only` root or outcome trials, retried attempts (`replaced_by_retry`),
control harnesses (`nop`, `oracle`), blank model keys, and rewards outside
`[0, 1]`. Internal GE observed runtimes delegate to
`task_run_times.bulk_task_run_times(..., run_keys=...)` for full rollups
(`benchmark is None`, paired with single-query reads of
`task_public_score_snapshots` and `build_internal_ge_scores_query(None, ...)`
filtered to candidate task IDs in Python) and to
`task_run_times.task_run_times(..., run_keys=...)` for `--benchmark NAME`
scoped runs, using each audience's run keys (sharing lineage pooling and
filters, with no separate `agent_name` filter). Full rollups include current
canonical publication members, non-superseded tasks outside current pins,
tasks with public snapshots and tasks with qualifying internal trials. This
lets a standalone fork inherit its family's runtime. The
[ranked writer](../architectures/catalog-search-index.md#publishing-and-refreshing-search-v2)
splits `plan_search_metrics_rollup` (`REPEATABLE READ READ ONLY`) from
`apply_search_metrics_rollup` (`READ COMMITTED`, skipped when the plan has no
diffs). The CLI's `--benchmark NAME` restricts evaluation and stale-row
pruning to that current publication and its pinned members.

Multiple public snapshot revisions for the same source key
(`(benchmark, source_adapter, source_url)` for tasks, `(source_adapter,
source_url)` for total `split_name = ''` benchmark snapshots) resolve to the
newest `(imported_at, source_revision)` row. Both internal GE trials and
public snapshots canonicalize model keys via `normalize_model_key` (trimmed,
casefolded bare model name after any provider prefix `/`) so the same model is
never double-counted across sources. Distinct active public sources merge by
canonical model key (averaging shared models) and take the median positive
runtime via `task_run_times.spread`. Multiple internal GE trials for one model
average within each model before cross-model statistics. When blending internal
GE and public evidence on a task, internal GE takes precedence for any model
it scored and for runtime, while public snapshots supply additional models and
fallback runtime without reading `tasks.declared_agent_timeout_sec`. `source`
is `blended` only when both sides contributed to the emitted scores or
runtime.

Empirical `difficulty_band` never touches `tasks.difficulty`. Tasks require
at least two distinct scored models (`model_count >= 2`) and classify
`mean_score >= 0.70` as `easy`, `>= 0.35` as `medium`, and `< 0.35` as
`hard`. Benchmark rollups aggregate member tasks' per-model scores over exact
`canonical_dataset_tasks` versions alongside total (`split_name = ''`)
benchmark snapshots, using the total snapshot when no member is scored or
when member coverage is below `0.5`, and blending member scores with the
total snapshot at coverage `>= 0.5`. Member-derived benchmark rows set
`difficulty_band` only when `model_count >= 2` and `scored_task_count /
total_task_count >= 0.5`; full-benchmark total snapshots require only
`model_count >= 2`.

Run `ge-ingest search-metrics rollup [--apply | --dry-run] [--benchmark
NAME]` (default `--dry-run`) to inspect or write changes; `--apply` takes
`pg_advisory_xact_lock(hashtext('zero-search-build'))` to serialize with the
ranked writer's decoupled plan/apply pass. Upserts guard
no-op writes with `ON CONFLICT (...) DO UPDATE ... WHERE (...) IS DISTINCT
FROM (...)` so unchanged rollups leave `updated_at` and
`search_v2_revisions.content_generation` unchanged. Stale rows whose evidence
disappeared are pruned strictly within the full or `--benchmark` scope.

## Nested benchmark leaderboard inputs

The benchmark adapter accepts relative POSIX globs within the input directory.
Literal column names take precedence over dotted paths, where decimal
components index lists from zero and remain string keys in mappings.

- `google/simpleqa-verified` reads `*/simpleqa_verified/*.json` under
  `result/` and averages `summary.mean_correct` by `model_config.name`.
  Seven of 11 files contain all 1,000 task IDs across the 10-model source.
- `swebench-multilingual/swebench-multilingual` reads `leaderboards.0.results`
  in the pinned `data/leaderboards.json` and divides `resolved` by 100 for
  each `model_display`. Twelve of 13 models have all 300 expected detail
  keys. MiniMax M2.5 has 297, including the truncated `mrdoob__three`.

Both sources use published summaries and leave runtime unknown.
