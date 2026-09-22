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
timestamp: "2026-09-22T19:03:17Z"
status: stable
sources:
  - "services/api/src/ge_api/services/dataset_filters.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "packages/ge-core/src/ge_core/task_taxonomy.py"
  - "services/orchestrator/src/ge_orchestrator/taxonomy_classification.py"
  - "web/src/app/(app)/benchmarks/benchmark-filters.tsx"
  - ".notes/planning/117-beast-native-publish-spec.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - ".notes/planning/117-dataset-import-admin-ui-plan.md"
verified:
  by: "codex"
  details: "Ticket 211 adds strictly validated evaluation-configuration fields to run reads and counts malformed historical identities as unresolved; the controlled taxonomy and publication semantics remain as documented below."
  at: "2026-09-22T19:03:17Z"
  method: "Implemented and read against the v1 controlled registry, OpenRouter adapters, retained classification report, Temporal classify-before-publish gate, atomic classification persistence, repeated-key API filters/facets, multi-select benchmark UI, and resumable operator backfill. The review pass added destructive-downgrade refusal, canonical-CLI gating, policy validation, atomic report installation, retryable provider outages, legacy rollout filters, zero-count selected facets, rotating unresolved backfill rows, and shared task-identity locks. Core/orchestrator 44, focused API/migration 346, and focused web 64 tests pass; OpenAPI, ruff, mypy, and OKF checks are recorded in the PR."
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
  - "services/api/src/ge_api/services/controlled_taxonomy.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_backfill.py"
  - "services/api/src/ge_api/routers/datasets.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/openapi.json"
  - "packages/ge-core/src/ge_core/task_taxonomy.py"
  - "packages/ge-core/src/ge_core/adapters/openrouter_taxonomy.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_workflow.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
  - "services/orchestrator/src/ge_orchestrator/taxonomy_classification.py"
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

## Controlled benchmark taxonomy

Version `v1` separates subject matter, evaluated capability, and interaction
environment. The registry contains 12 domains, 16 capabilities, and nine
environments with stable keys, definitions, display order, selection caps, and
required primary assignments for domain and capability.

New dataset publications classify the retained task evidence after curation and
before publication. OpenRouter's Jev decisions endpoint (`typesafe/jev-1.13`) is
the primary classifier; the structured `openai/gpt-5.4-mini` fallback runs only
for transport, schema, confidence, ambiguity, or capacity failures. An
unresolved task stops publication. The canonical report is retained in the
envelope and its classifier run plus assignments are written atomically with the
publication.

Both the Temporal workflow and direct canonical CLI require that report for a
new write. The CLI accepts only canonical JSON via `--taxonomy-report`. A report
is installed through a same-directory temporary file and exclusive link, so a
worker crash cannot leave a partial document at the authoritative path. When
both OpenRouter routes fail in transport, Temporal retries the classify activity;
schema, confidence, capacity, and unresolved decisions remain terminal.

Task reads expose canonical assignment arrays while preserving scalar `domain`
and `category` as primary-label compatibility projections. Dataset filters accept
repeated `domain` and `capability` keys, with OR inside an axis and AND across
axes. `category` remains a deprecated capability alias. Environment assignments
are stored and displayed by task reads but are not a benchmark filter in v1.
During rollout, dataset filters also match the legacy scalar values so existing
benchmarks remain discoverable before the controlled backfill reaches them.
The backfill records unresolved attempts and orders never-attempted tasks first,
then the oldest unresolved attempt, preventing a full unresolved batch from
starving later tasks. It shares publication's task-identity advisory locks and
rechecks assignments after locking before it spends classifier calls.

## Benchmark discovery

The Benchmarks screen filters current publications (one newest publication per
name) with searchable multi-select Domain and Capability selectors populated from the controlled registry.
Stable keys are stored in URLs while human labels are rendered in the controls.

`GET /datasets` accepts `q`, repeated `domain`, repeated `capability`, the deprecated `category` alias, and `search_tasks=false`.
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

`GET /datasets/facets` takes the same filters and returns `domains`, `capabilities`, and a compatibility `categories` alias, each containing stable keys, labels, values, and distinct benchmark counts. Counts represent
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
