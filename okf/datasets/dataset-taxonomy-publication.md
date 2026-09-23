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
timestamp: "2026-09-22T17:05:11Z"
status: stable
sources:
  - "services/api/src/ge_api/services/dataset_filters.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "web/src/app/(app)/benchmarks/benchmark-filters.tsx"
  - ".notes/planning/117-beast-native-publish-spec.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - ".notes/planning/117-dataset-import-admin-ui-plan.md"
verified:
  by: "controller"
  at: "2026-09-20T20:19:38Z"
  method: "ticket 460: openapi.json gained one new CredentialProvider enum value (deepseek), the only reason this note was mapped; re-read against the dataset taxonomy and publication pipeline -- unaffected, nothing here changed. Earlier: ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- the dataset taxonomy and publication pipeline is not touched by it and nothing this note documents changed. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, dataset taxonomy and publication is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); ticket 425 layer B: schemas.py's REWARDKIT_JUDGE shape validator now also admits an openai/cheaperinference/<model> route; no dataset or taxonomy schema change (coverage-policy mapping only). then as before: ticket 424 (head e5b9a883, 2026-09-17T00:23:09Z): schemas.py gains CredentialModelsRead for the per-credential priced listing; no dataset or taxonomy schema change (coverage-policy mapping only); then as before: ticket 419 part A: hooks.ts terminal handling for a complete event with no trajectory; nothing this page claims changed; then as before: PR 412 r1: schemas.py gained the additive AgentCatalogModelRead.provider field; nothing this page claims changed; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; dataset taxonomy and publication are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: TrialRead gains grading_judge_switchable (schemas.py, OpenAPI); dataset schemas unchanged; then as before: GradingRetryRequest gains reviewed judge selectors (schemas.py); dataset schemas unchanged; then as before: ticket 415: per-launch gcpbatch boot disk; then as before; then as before: launch-options layer 3 restacked on PR 387 r2; then as before: PR 387 r2: request validators allow options on one exact target; dataset contract unchanged; then as before: launch-options layer 2: schemas.py adds LaunchOptionRead and agent_options; dataset contract unchanged; then as before: hooks.ts start() forwards modelEffort; run outcome and dataset publication paths unchanged, web suites 1030 green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: useVault agentRoster opt-in restored for the settings module; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Re-attested after the shared web hook separated stored-credential authority from optional provider discovery. Dataset taxonomy, filters, and publication behavior are unchanged; the PR348 touched-surface gate passed 6,393 Python and 1,416 web tests. Earlier (main): ticket 462 (2026-09-22): reviewed against this note after a change to a file this concept is also mapped to (schemas.py's AgyModelJobEnvSelectors now validates by shape instead of a frozen list; hooks.ts's judge-catalog comment now says agy is live-enumerated too); no dataset or taxonomy schema change (coverage-policy mapping only). ticket 452 (2026-09-20): GET /trials/{id}/files gained a `directory` query parameter, `directories` in TrialFileListing and a nullable `modified_at` (a shipped tree is now listed from its layer manifest, which records no mtime); openapi.json and web/src/data/trial-stream.ts follow. Re-read against services/api/src/ge_api/routers/trials.py, services/api/src/ge_api/services/trial_artifacts.py and trial-stream.ts -- the dataset taxonomy and publication pipeline is not touched by it and nothing this note documents changed. Earlier: ticket 448: web/src/data/trial-stream.ts and hooks.ts gained a reset stream event (a retried VM's preview starts over); re-reviewed, dataset taxonomy and publication is not touched by it and nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. Earlier: merged main; re-reviewed, nothing this note documents changed. merged main; re-reviewed, nothing this note documents changed. Earlier: ticket 427: reviewed against this note after a change to a file this concept is also mapped to (defer the gcpbatch registry liveness probe to the worker); ticket 425 layer B: schemas.py's REWARDKIT_JUDGE shape validator now also admits an openai/cheaperinference/<model> route; no dataset or taxonomy schema change (coverage-policy mapping only). then as before: ticket 424 (head e5b9a883, 2026-09-17T00:23:09Z): schemas.py gains CredentialModelsRead for the per-credential priced listing; no dataset or taxonomy schema change (coverage-policy mapping only); then as before: ticket 419 part A: hooks.ts terminal handling for a complete event with no trajectory; nothing this page claims changed; then as before: PR 412 r1: schemas.py gained the additive AgentCatalogModelRead.provider field; nothing this page claims changed; then as before: attested 2026-09-16: studio-load layer 2 added three vault actions (endpoints.load/unload/loadProgress) to data/hooks.ts; dataset taxonomy and publication are untouched; then as before: attested 2026-09-16 (studio-load layer 1): EndpointModelRead gained an additive load_options field and openapi.json gained the Studio load/unload/progress routes; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint contract gained PATCH /settings/endpoints/{id} (EndpointUpdate) and the web endpoints.update action; nothing this page claims changed; then as before: attested 2026-09-15: the endpoint model contract gained PATCH …/models/{alias} with declared_quantization and quantization_source, and migration d4e5f6a7b8c9 (server kinds, declared quantization) is the schema head; then as before: TrialRead gains grading_judge_switchable (schemas.py, OpenAPI); dataset schemas unchanged; then as before: GradingRetryRequest gains reviewed judge selectors (schemas.py); dataset schemas unchanged; then as before: ticket 415: per-launch gcpbatch boot disk; then as before; then as before: launch-options layer 3 restacked on PR 387 r2; then as before: PR 387 r2: request validators allow options on one exact target; dataset contract unchanged; then as before: launch-options layer 2: schemas.py adds LaunchOptionRead and agent_options; dataset contract unchanged; then as before: hooks.ts start() forwards modelEffort; run outcome and dataset publication paths unchanged, web suites 1030 green; then as before: roster offers credential_choices when several usable credentials fit an agent; launcher picks explicitly, BYO gateway routes listed as picks; then as before: useVault agentRoster opt-in restored for the settings module; then as before: PR236: /agents page sends each repeated catalog model list once (shared_models + models_ref), client hydrates; 18.2 MB -> 369 KB measured on the dev DB; roster tests 63, client tests, web suite 1464 green; then as before: Re-attested after the shared web hook separated stored-credential authority from optional provider discovery. Dataset taxonomy, filters, and publication behavior are unchanged; the PR348 touched-surface gate passed 6,393 Python and 1,416 web tests."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/datasets/benchmark-suites.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
covers:
  - "services/api/src/ge_api/services/dataset_filters.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "services/api/src/ge_api/routers/datasets.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/openapi.json"
  - "web/src/data/dataset-client.ts"
  - "web/src/data/hooks.ts"
  - "web/src/app/(app)/benchmarks/benchmark-filters.tsx"
  - "web/src/app/(app)/benchmarks/benchmarks-index.tsx"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
supersedes:
  - ".notes/planning/117-beast-native-publish-spec.md"
---

# Dataset Taxonomy and Publication Pipeline

## Domain Classification Taxonomy

The following are conceptual capability groupings. Persisted task domains and
categories are free-form source metadata, not this fixed vocabulary:

1. **Software Engineering (SWE)**: Code editing, bug fixing, test suite generation, repository navigation (e.g. SWE-bench, APEX SWE tasks).
2. **Office Productivity & Multi-Tool**: Spreadsheet calculations, document processing, database queries, email automation (e.g. APEX Agents).
3. **Web & Browser Automation**: DOM interaction, multi-page workflows, visual element selection (e.g. WebArena, AgencyBench).
4. **Data Science & Analytics**: Exploratory data analysis, machine learning model training, chart generation (e.g. DS-Bench).
5. **Operating System & Terminal**: Linux sysadmin tasks, package compilation, configuration debugging.

## Benchmark discovery

The Benchmarks screen filters current publications (one newest publication per
name) with searchable Domain and Category selectors populated from PostgreSQL.
The labels remain unchanged: Health, Healthcare, medicine, and medical are
separate choices. No taxonomy backfill or synonym registry is required.

`GET /datasets` accepts `q`, `domain`, `category`, and `search_tasks=false`.
Keyword search is a case-insensitive literal substring of benchmark name,
organization, or description. Opting into task search additionally examines
member-task name, title, summary, domain, category, and tags. It never fetches
bundle contents or instructions. Domain and category are exact matches and must
hold on the same visible, publication-pinned task. A task keyword match must
hold on that same task; a benchmark metadata match qualifies its taxonomy-matching
tasks without requiring them to repeat the keyword.

Published task inspection uses the same immutable bundle identity pinned by the
catalog. The tree request reads the layer manifest; a file click then retrieves
only the selected content-addressed UTF-8 blob after applying task visibility.
It does not scan the dataset, mutate a draft, or materialize the full bundle.

Filters apply before pagination and ordering-digest calculation. Scored-run
counts retain their existing visibility and grade eligibility rules. The response
adds nullable `matching_task_count`: populated for taxonomy or opted-in task
search, otherwise null. `task_count` remains the full publication inventory.

`GET /datasets/facets` takes the same filters and returns `domains` and
`categories`, each containing `{value, benchmark_count}` rows. Counts represent
distinct current benchmarks with matching visible members, not task totals. Each
facet applies the other filters while omitting its own selection. Blank labels
are omitted; options sort by count descending, then label.

Pending keywords survive changes to domain, category, or task-search scope.
Clear filters and browser navigation discard pending keyword edits.
The screen persists controls in URL parameters, debounces keywords by 300 ms,
and cancels obsolete requests. Query keys include identity and filters. The
frontend does not walk the task corpus to derive filters. Every datasets page
advertises `filtering_supported: true`; filtered reads require that capability
on every page, so an older server that ignores query parameters produces a
filtering error. Unfiltered reads retain compatibility with older servers,
including the corpus fallback when the datasets endpoint is unavailable.

A read-only inspection on 2026-09-08 found 157 current benchmarks, all with
descriptions, 84,623 task memberships, 230 domains, and 189 categories. These
are a dated development-database snapshot, not fixed acceptance totals.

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


## Shared API readiness contract (2026-09-10)

The shared API schemas now expose `rebuild_required` on execution-lane readiness,
allowing queued benchmark launches during automatic runner image preparation.
Dataset publication and taxonomy fields retain their existing meaning; see
[run submission](../architectures/run-submission.md#automatic-runner-image-recovery-2026-09-10).

The same shared schema now exposes server-authoritative credential options and
credential-bound agent model routes for CheaperInference. These fields affect
run setup only; dataset identities, filters, manifests, and publication states
remain unchanged.
