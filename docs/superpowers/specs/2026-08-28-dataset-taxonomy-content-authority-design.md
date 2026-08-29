---
okf_summary_path: okf/datasets/dataset-taxonomy-publication.md
---

> **OKF summary:** [`okf/datasets/dataset-taxonomy-publication.md`](../../../okf/datasets/dataset-taxonomy-publication.md)
> This legacy document remains the complete reference until migration is verified.

# Dataset Taxonomy and Content-Addressed Import Authority

Status: approved in conversation on 2026-08-28

Branch: `feat/dataset-taxonomy-content-authority`

## Problem

The dataset pipeline currently runs full Git cleanliness checks against a very large local
catalog before several Temporal activities. The catalog is operated as a beast-local progress
list and directory tree, not as a runtime Git checkout. A 600-task import spent more than ten
minutes in `git status --untracked-files=all` before curation began.

The benchmark taxonomy also conflates two independent concepts. PostgreSQL and the API expose
only `tasks.domain`, while the benchmark UI labels those values as sectors. Existing values mix
industries such as Private Equity with work types such as Research and Code.

## Goals

1. Make the local progress list and selected dataset directory the runtime import source of truth.
2. Remove Git and converter-checkout inspection from catalog sync and Temporal activities.
3. Use canonical curation bytes and digests as publication authority.
4. Model `domain` and `category` as separate, nullable, dynamic task metadata.
5. Match cosmetic variants without imposing a fixed taxonomy.
6. Backfill existing benchmark-reference tasks from source evidence.
7. Show and filter both fields on benchmark and task surfaces.
8. Make missing taxonomy easy to audit without inventing an `Uncategorized` value.
9. Backfill original publication dates for Apex Agents and AgencyBench.
10. Reimport the corrected, runnable 14-task AgencyBench bundle through Temporal.

## Non-goals

- Editing AgencyBench task/verifier conversion. The corrected local bundle is already the source.
- Automatically merging semantic neighbors such as Coding and Software Engineering.
- Introducing a fixed list of allowed domains or categories.
- Running an LLM during an import or taxonomy backfill.
- Changing Harbor execution, grading, or verifier ownership.

## Vocabulary

- **Domain**: the task's subject area, industry, or operating context, such as Sports,
  Healthcare, Biotechnology, or Private Equity.
- **Category**: the kind of work performed, such as Research, Code, Backend, Analysis, or
  Spreadsheet.
- **Raw value**: the value present in source metadata.
- **Canonical label**: the display/filter value chosen after lexical normalization and aliases.
- **Alias**: an explicitly confirmed mapping from one normalized value to a canonical label.
- **Suggestion**: a possible semantic match requiring review; it never changes task metadata.

Both vocabularies are open. A previously unseen trustworthy value is valid product metadata.
Either field may be absent.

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

## Taxonomy extraction and matching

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

Task list/detail schemas return nullable `domain` and `category`. Task filtering accepts both;
when both are present the predicates are combined with AND. Facets support both fields and omit
null values.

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

The benchmark detail page displays two independent facet rows labeled **Domain** and
**Category**. Selecting values from both applies an AND filter. Task rows and task details show
both chips when present and omit missing chips.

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
- Missing taxonomy does not fail import or backfill; it appears in the audit report.
- Ambiguous semantic matches create suggestions and do not alter canonical values.
- Backfill database updates are bounded and transactional per batch.
- Existing successful publications and retained envelopes remain immutable.

## Verification

The implementation must prove:

1. catalog sync and every Temporal activity issue zero Git subprocesses;
2. a selected local runnable dataset completes the full Temporal path;
3. mutation during curation is still refused;
4. retry/replay uses the retained envelope and exact manifest;
5. domain and category parse independently from representative source shapes;
6. cosmetic variants normalize together while semantic neighbors remain separate;
7. missing values remain null and appear in the audit report;
8. dry-run and applied backfills report the same candidate decisions;
9. existing benchmark tasks are backfilled without changing immutable digests;
10. domain/category API filters compose with AND and facets omit nulls;
11. benchmark UI renders and filters both dimensions without sector terminology;
12. Apex Agents and AgencyBench dates render above their descriptions;
13. migration upgrade/downgrade and single-head checks pass;
14. the repository's required Python and affected web verification gates pass;
15. corrected AgencyBench imports as a new immutable publication and becomes the current
    benchmark reference without altering its previous publication.

## Rollout

1. Merge schema and runtime changes.
2. Apply migrations, including the two publication dates.
3. Sync the local progress list without a converter or Git preflight.
4. Run taxonomy backfill in dry-run mode and retain its report.
5. Review missing values and semantic suggestions.
6. Apply the backfill and verify benchmark facets/counts.
7. Import one small finished dataset through Temporal.
8. Assign the corrected AgencyBench manifest its next dataset publication version, reimport its
   14 runnable tasks through Temporal, and verify the current benchmark reference moves to it.
9. Resume alphabetical imports one at a time, using run history as the operational source of
   truth.

## Branch boundaries

This branch owns import authority, taxonomy schema/extraction/backfill, date backfill, API
contracts, benchmark/task UI, tests, and operator documentation. It does not touch AgencyBench's
task prompts, verifier files, or rubric conversion. The operational reimport may advance only
AgencyBench's dataset publication version after confirming the correction; this branch owns the
corrected bundle's publication and current-reference cutover.
