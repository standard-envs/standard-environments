---
okf_summary_path: okf/datasets/dataset-taxonomy-publication.md
---

> **OKF summary:** [`okf/datasets/dataset-taxonomy-publication.md`](../../../okf/datasets/dataset-taxonomy-publication.md)
> This legacy document remains the complete reference until migration is verified.

# Dataset Taxonomy and Content-Addressed Import Authority

Status: amended on 2026-09-22 by the controlled-taxonomy implementation

Branch: `feat/dataset-taxonomy-content-authority`

## Problem

The dataset pipeline currently runs full Git cleanliness checks against a very large local
catalog before several Temporal activities. The catalog is operated as a beast-local progress
list and directory tree, not as a runtime Git checkout. A 600-task import spent more than ten
minutes in `git status --untracked-files=all` before curation began.

The benchmark taxonomy also conflates two independent concepts. PostgreSQL and the API expose
only `tasks.domain`, while the benchmark UI labels those values as sectors. Existing values mix
industries such as Private Equity with work types such as Research and Code.

## 2026-09-22 controlled-taxonomy amendment

This amendment supersedes three earlier decisions: domain/category remain open vocabularies,
missing values remain publishable, and classification never calls a model. Those rules produced
hundreds of variants in the same selectors. The variants differ in spelling, granularity, subject,
capability, and environment.

The canonical taxonomy is now versioned and closed across three independent axes:

- **Domain** describes subject matter and has 12 terms, with at most three assignments and one
  required primary term.
- **Capability** replaces the product word Category, has 16 terms, at most five assignments, and
  one required primary term.
- **Environment** describes the interaction interface and has nine terms with at most three
  assignments. It is stored for inspection but is not a benchmark filter in this release.

The exact keys, labels, definitions, order, and selection policies live in
`packages/ge-core/src/ge_core/task_taxonomy.py`. URLs and storage use stable keys. Labels are
display text. `tasks.domain` and `tasks.category` remain compatibility projections of the primary
domain and capability labels.

Public benchmark catalogs and papers commonly divide taxonomies by subject or scenario, capability
or task type, and interaction environment. The design was compared with
[HELM](https://arxiv.org/abs/2211.09110),
[BIG-bench](https://arxiv.org/abs/2206.04615),
[Hugging Face Tasks](https://huggingface.co/tasks),
[AgentBench](https://arxiv.org/abs/2308.03688),
[GAIA](https://arxiv.org/abs/2311.12983),
[WorkArena](https://arxiv.org/abs/2403.07718), and
[OSWorld](https://arxiv.org/abs/2404.07972). These sources informed the axes and coverage. The GE
registry remains a product-owned versioned contract.

### Classification and publication

New Temporal histories run `dataset_classify` after curation and before publication. The activity
extracts bounded evidence from the retained task bundle, hashes content evidence independently of
task identity, and reuses identical decisions within a report. It retains full evidence only for
one concurrency window and replaces invalid UTF-8 deterministically. It calls OpenRouter Jev
`typesafe/jev-1.13` first. Transport, schema, low-confidence, near-threshold, and over-capacity
outcomes invoke the structured `openai/gpt-5.4-mini` fallback. An unresolved fallback stops
publication. Permanent provider rejections such as invalid credentials stop without invoking the
fallback or consuming the activity's outage retries.

The activity writes canonical `taxonomy-classification.v1.json` bytes once inside the retained
envelope. Each completed classifier batch is stored as its own immutable progress record. These
records grow linearly with the task count, and concurrent attempts can add batches without
replacing a longer saved prefix. A retry re-extracts and validates the saved task prefix and
evidence digests before it resumes, bounding replay after a later transport or rate-limit failure
to the current batch. A stale classifier version or changed evidence discards the progress cache
and rebuilds it. The final report supersedes and removes the progress directory; retries validate
and reuse those exact final bytes. Publication reconstructs evidence from the validated task
snapshots and checks every task
identity and digest before object upload. It then writes the immutable classifier run and current
assignments in the same transaction as the dataset membership. The database seeds
the v1 registry, enforces its foreign keys, permits one primary per task/axis, and rejects updates
or deletes to classifier runs.

### API, UI, and compatibility

Task reads expose `domains`, `capabilities`, and `environments` as key/label/primary/confidence
objects while retaining nullable scalar `domain` and `category`. Dataset filtering accepts repeated
`domain` and `capability` keys, applies OR within an axis and AND between axes, and keeps `category`
as a deprecated capability alias. Facets return stable keys, labels, and distinct benchmark counts.
Filters accept both a facet's stable key and its compatibility `value` label, so older clients can
round-trip the value returned by the server.
Until a task has a v1 assignment, its legacy scalar remains a temporary facet key and label.

The benchmark UI uses multi-select **Domain** and **Capability** controls. It writes repeated stable
keys to the URL, displays labels, and can remove one selected chip at a time. Environment is not a
filter until the catalog has enough classified coverage to make it useful.

### Backfill and rollout

`ge-ingest controlled-taxonomy-backfill` classifies published benchmark-reference tasks in bounded
batches. It supports deterministic current-benchmark dry-run sampling, independently committed
apply batches, explicit task correction, concurrency limits, evidence-digest reuse, and resumability
from missing v1 assignments. The journal freezes the ordered worklist before processing it. Per-task
reports retain decisions, evidence digests, route metadata, tokens, and exact provider-reported cost.
A cumulative application budget and the dedicated
OpenRouter key's hard cap independently stop new calls. A task
shared by several publications uses the newest publication and a dataset-id tie-breaker as its one
authoritative evidence context. Model calls run without task locks; apply takes locks afterward,
rechecks assignments, and writes only tasks that remain unassigned. The
older `dataset-taxonomy-backfill` remains available only for the legacy free-form projection during
the transition.

Each model-backed invocation holds a taxonomy-version session advisory lock on a pinned connection
without keeping a transaction open. A heartbeat cancels batch work if the lock connection is lost.
Before calls, an atomic JSONL journal records the stage worklist, selected task IDs, and
dedicated-key usage checkpoint. After commit it records the task-level classified result
before provider postflight. Every batch uses a fresh transaction; a restart resumes from that result
or from database assignments and reconciles any open journal batch with immutable runs and provider
usage. The journal charges the greater of cumulative response cost and provider-observed usage
for each open batch. Usage observed while no batch is open advances the checkpoint without being
charged to that journal unless a completed batch still has unresolved accounting. The CLI charges
later provider settlement to that batch before accepting the accounting acknowledgement. Unknown
cost, unavailable provider metadata, or
backwards key usage blocks further scheduling.
`controlled-taxonomy-status --require-complete` succeeds only
when every reachable benchmark task has v1 assignments and each task's latest attempt is accepted.
Migration success does not prove the code is deployed. Deployment does not prove the existing
corpus is classified, and completed classification does not prove the browser uses those results.

The journal records assignment classification IDs before calls, so crash recovery distinguishes a
new committed correction from the assignment that existed before it. Only accepted or concurrently
assigned tasks consume the resumable task budget; any unresolved batch stops the invocation and is
eligible on an operator-initiated resume. Evidence materialization uses the requested concurrency,
while budgeted classifier work admits one task decision at a time. The exact
cost is available only after the decision finishes. The provider hard cap
therefore limits the cost of that single in-flight task. The CLI refuses a batch
when the key's remaining hard cap exceeds the remaining application budget.

## Goals

1. Make the local progress list and selected dataset directory the runtime import source of truth.
2. Remove Git and converter-checkout inspection from catalog sync and Temporal activities.
3. Use canonical curation bytes and digests as publication authority.
4. Model domain, capability, and environment as separate controlled dimensions.
5. Preserve compatibility projections while using stable taxonomy keys for canonical filtering.
6. Backfill existing benchmark-reference tasks from source evidence.
7. Show and filter both fields on benchmark and task surfaces.
8. Make missing taxonomy easy to audit without inventing an `Uncategorized` value.
9. Backfill original publication dates for Apex Agents and AgencyBench.
10. Reimport the corrected, runnable 14-task AgencyBench bundle through Temporal.

## Non-goals

- Editing AgencyBench task/verifier conversion. The corrected local bundle is already the source.
- Automatically merging semantic neighbors such as Coding and Software Engineering.
- Changing Harbor execution, grading, or verifier ownership.

## Vocabulary

- **Domain**: the task's subject area, industry, or operating context, such as Sports,
  Healthcare, Biotechnology, or Private Equity.
- **Capability**: the kind of work performed, selected from the v1 controlled registry.
- **Raw value**: the value present in source metadata.
- **Canonical label**: the display/filter value chosen after lexical normalization and aliases.
- **Alias**: an explicitly confirmed mapping from one normalized value to a canonical label.
- **Suggestion**: a possible semantic match requiring review; it never changes task metadata.

The raw legacy fields remain readable during migration. Canonical assignments must reference the
versioned registry, and new publication requires primary domain and capability assignments.

## Runtime import authority

### Catalog sync

`catalog.json` is the progress list. Its validated bytes and readiness entries determine which
datasets can be started. Sync will:

1. read `catalog.json` once;
2. validate its closed schema, logical paths, task counts, readiness, and blockers;
3. persist the exact catalog digest and mapping digest for every active definition;
4. stop accepting or inspecting a converter checkout;
5. run no Git command.

Historical `catalog_commit` and `plugin_commit` values remain readable for prior evidence but
become nullable and are not populated for new definitions. The CLI, API, and admin UI stop
presenting Git state as a publication prerequisite.

The current adoption activity does not execute a converter. New definitions use a stable
catalog-adoption adapter identity rather than `plugin@<commit>`.

### Temporal workflow

Temporal operates on one registered definition and one local dataset tree:

1. `prepare` validates the selected definition, source manifest, and declared task count.
2. `convert` remains an adoption boundary and records the same inventory without rereading Git.
3. `curate` safely reads the selected tree and writes the retained evidence envelope.
4. `publish`, `verify`, and `replay` use only that envelope and its canonical manifest.
5. `cleanup` retains the envelope and marks the run complete.

The repeated `_assert_revisions` calls and `clean_git_revision` runtime dependency are removed.
No activity rereads the source tree after curation.

### Mutation and replay safety

The curator's descriptor-relative reads, no-follow rules, before/after file identity checks, and
canonical hashing remain the protection against source mutation during the authoritative read.
A detected mutation fails curation. A completed envelope binds every published byte by digest.
Temporal retries reuse that envelope and exact manifest; replay must still return `duplicate`
with the same dataset ID.

The progress list's source revision is an operator assertion about the finished local dataset.
The importer does not independently prove that assertion through Git.

## Legacy taxonomy extraction and matching

### Source precedence

Parsing keeps domain and category independent. Each task is evaluated in this order:

1. explicit task metadata for the requested field;
2. converter/upstream metadata for that field;
3. dataset-level metadata as a fallback;
4. tags and keywords that make one field unambiguous;
5. deterministic README evidence supported by a known heading or metadata pattern.

Free-form prose is evidence for an audit suggestion, not sufficient by itself for an automatic
semantic classification. A field with no trustworthy evidence remains `NULL`.

The parser must stop treating `category`, `domain`, and `upstream_domain` as synonyms. Existing
description-prefix compatibility remains only where the prefix's meaning is known for that
converter.

### Lexical normalization

Automatic matching handles cosmetic identity only:

- Unicode normalization;
- leading/trailing whitespace;
- case folding;
- repeated whitespace;
- hyphen and underscore separators.

For example, `private-equity`, `Private_Equity`, and `private equity` share one normalized key.
The canonical display label remains stable. Category and domain have separate namespaces.

### Aliases and suggestions

Confirmed aliases are stored independently for category and domain. An alias may map a different
normalized key to an existing canonical label.

Near matches may be recorded as suggestions with their source dataset, task, raw value, proposed
label, and matching reason. Suggestions never auto-merge or mutate tasks. No taxonomy-management
UI is required in this branch; the audit command exposes them for later review.

The immutable bundle remains the authority for the raw source value. Indexed task rows store the
canonical display values used by the API and filters.

## Data model and API

`tasks.domain` becomes nullable and retains the name `domain`. A nullable `tasks.category` column
is added. There is no `sector` database field.

The taxonomy alias/suggestion records use a closed `kind` discriminator of `domain` or
`category`. Uniqueness is scoped by kind so the same text can exist independently in both.

Task list/detail schemas retain nullable `domain` and `category` and add canonical assignment
arrays. Dataset filtering uses repeated `domain` and `capability` keys; `category` is a deprecated
capability alias. Filters combine with OR within one axis and AND across axes.

The benchmark page query parameter becomes `domain`. It may read the historical `sector`
parameter as a temporary compatibility alias, but generated links use only `domain`.

Authoring and ingestion paths preserve both fields. Existing consumers that only read `domain`
continue working after its nullable contract is adopted.

## Backfill

An idempotent operator command backfills benchmark-reference tasks. It will:

1. enumerate finished catalog entries and their local task roots;
2. map catalog membership to existing canonical tasks;
3. parse domain and category with the production extractor;
4. normalize and apply confirmed aliases;
5. update only benchmark-reference task projections;
6. record missing values and suggestions;
7. support dry-run output before database mutation;
8. report per-dataset totals for populated, missing, changed, and ambiguous values.

The command never rewrites immutable task bundles or canonical manifests. Re-running it after an
alias or parser improvement converges on the same indexed metadata.

Missing reports identify the dataset/task and likely evidence locations: `task.toml`,
`dataset.toml`, tags/keywords, and README paths or headings. Missing metadata remains missing in
the product rather than appearing as `Uncategorized` or a dataset-family guess.

## Product behavior

The benchmark detail page displays two independent multi-select facet rows labeled **Domain** and
**Capability**. Selecting values from both applies an AND filter. Task rows and task details show
canonical chips and retain legacy scalars for compatibility.

The benchmark index remains grouped by benchmark, not by taxonomy. Counts shown on a benchmark
detail page are scoped to that benchmark's membership.

The existing UI use of the word `sector` is replaced with `domain` in labels, types, comments,
hooks, and generated URLs.

## Original publication-date backfill

A migration fills `canonical_dataset_publications.source_published_at` only where currently null:

- `apex-agents/apex-agents`: `2026-01-14T15:14:34Z`, resolved from pinned Hugging Face revision
  `92c86856cf1b11f9833a8a076b3a45a63afa3929`;
- `gair/agencybench`: `2026-01-19T10:43:31Z`, resolved from pinned Hugging Face revision
  `ea9008235da1864d00380f56e48c18270e84518c`.

The date migration updates the existing publication without changing its immutable content. The
corrected AgencyBench publication imported through Temporal resolves and stores the same pinned
source date normally.

## Corrected AgencyBench reimport

The local progress list currently marks `gair/agencybench` runnable with 14 tasks at
`agencybench/tasks`, sourced from pinned revision
`ea9008235da1864d00380f56e48c18270e84518c`. Its corrected task instructions keep public
deliverables agent-side and rubric/ground-truth material verifier-side.

The existing canonical publication is immutable. Because the corrected bundle changes content
without changing the pinned upstream revision, it must use the next distinct dataset publication
version rather than attempting to replace the existing identity in place. Exact publication
replay remains a duplicate; changed bytes under an already-published identity remain an
`identity_conflict`.

After the no-Git runtime path and taxonomy projection are deployed, AgencyBench is reimported
through the normal Temporal workflow. The run must publish the corrected content, retain the old
publication as historical evidence, populate domain/category from its task metadata, and expose
the corrected publication as the current benchmark reference.

## Failure behavior

- Invalid progress-list entries fail sync with `catalog_invalid`.
- Blocked or over-limit entries remain visible but cannot start.
- Missing local paths or count drift fail before curation.
- Source mutation during curation fails without publication.
- Missing or unresolved controlled taxonomy fails new publication before database mutation.
- The controlled backfill reports unresolved rows and leaves them eligible for a later retry.
- Backfill database updates are bounded and transactional per batch.
- Existing successful publications and retained envelopes remain immutable.

## Verification

The implementation must prove:

1. catalog sync and every Temporal activity issue zero Git subprocesses;
2. a selected local runnable dataset completes the full Temporal path;
3. mutation during curation is still refused;
4. retry/replay uses the retained envelope and exact manifest;
5. domain, capability, and environment assignments are closed-registry values;
6. low-confidence or malformed Jev responses use the structured fallback;
7. unresolved classification prevents publication;
8. dry-run and applied controlled backfills classify the same candidates;
9. existing benchmark tasks are backfilled without changing immutable digests;
10. repeated domain/capability API filters use OR within and AND across axes;
11. benchmark UI renders Domain and Capability using stable keys;
12. Apex Agents and AgencyBench dates render above their descriptions;
13. migration upgrade/downgrade and single-head checks pass;
14. the repository's required Python and affected web verification gates pass;
15. corrected AgencyBench imports as a new immutable publication and becomes the current
    benchmark reference without altering its previous publication.

## Rollout

1. Merge and deploy the runtime changes, then record the merged and deployed revisions separately.
2. Apply migrations, including the two publication dates; migration success does not classify the
   existing corpus.
3. Sync the local progress list without a converter or Git preflight.
4. Run the deterministic 200-task controlled-taxonomy dry run with a dedicated capped key and retain
   its journal. Stop unless both primary axes meet the review threshold and projected spend fits the
   approved cap.
5. Apply a 100-task canary, verify committed cost and zero unresolved tasks, then verify facets,
   filters, and browser behavior.
6. Apply current-publication batches followed by historical reachable batches, resuming from the
   same reports after interruption.
7. Run strict status, database invariants, facet-key validation, single-axis and combined API reads,
   and browser acceptance. Retain exact web/API origins with the merged commit and provider evidence.
8. Import one small finished dataset through Temporal.
9. Assign the corrected AgencyBench manifest its next dataset publication version, reimport its
   14 runnable tasks through Temporal, and verify the current benchmark reference moves to it.
10. Resume alphabetical imports one at a time, using run history as the operational source of
   truth.

The operational commands, journal crash windows, exit statuses, correction flow, and final evidence
contract are in [`controlled-taxonomy-rollout.md`](../../runbooks/controlled-taxonomy-rollout.md).

## Branch boundaries

This branch owns import authority, taxonomy schema/extraction/backfill, date backfill, API
contracts, benchmark/task UI, tests, and operator documentation. It does not touch AgencyBench's
task prompts, verifier files, or rubric conversion. The operational reimport may advance only
AgencyBench's dataset publication version after confirming the correction; this branch owns the
corrected bundle's publication and current-reference cutover.
