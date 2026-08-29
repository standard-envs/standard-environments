---
okf_summary_path: okf/datasets/dataset-taxonomy-publication.md
---

> **OKF summary:** [`okf/datasets/dataset-taxonomy-publication.md`](../../../okf/datasets/dataset-taxonomy-publication.md)
> This legacy document remains the complete reference until migration is verified.

# Dataset Domain and Category Taxonomy Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add independent dynamic `domain` and `category` metadata to every ingestion/read surface, backfill benchmark tasks from local source evidence, show both dimensions in the benchmark UI, backfill Apex Agents and AgencyBench dates, and publish the corrected AgencyBench version.

**Architecture:** One deterministic taxonomy extractor reads explicit task, upstream, dataset, tagged, and heading-based evidence without an LLM. PostgreSQL keeps nullable task projections plus separate canonical terms, confirmed aliases, and non-mutating review suggestions; the same resolver serves new ingest and the idempotent local-catalog backfill. API and UI treat domain and category as independent AND-composed filters, and canonical dataset listing selects the newest publication per benchmark name while historical IDs remain directly readable.

**Tech Stack:** Python 3.13, Pydantic, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL, React 19, Next.js 16, TypeScript, Zod, Vitest, Testing Library, pytest.

**Spec:** `docs/superpowers/specs/2026-08-28-dataset-taxonomy-content-authority-design.md`

## Global Constraints

- Domain means subject area, industry, or operating context; category means type of work.
- Both vocabularies are open and dynamic. No enum or fixed list of allowed labels is introduced.
- Domain and category are independent, nullable task-level fields; dataset-level values are fallback evidence only.
- Missing values remain `NULL`; neither `Uncategorized` nor a dataset-family name is substituted.
- Cosmetic identity uses Unicode normalization, case folding, whitespace collapse, and hyphen/underscore separator equivalence.
- Confirmed aliases are scoped by field. Near matches create review suggestions and never auto-merge or mutate tasks.
- Free-form prose alone does not automatically assign semantic taxonomy.
- The backfill changes only mutable benchmark-reference projections, never immutable task bundles, canonical manifests, or retained envelopes.
- Domain and category filters compose with AND; facet values omit nulls.
- AgencyBench task prompts, verifier files, and rubric conversion are not edited.
- Corrected AgencyBench publishes as a new immutable dataset version; its earlier publication remains addressable by ID.

---

## File map

- `services/api/migrations/versions/20260828_0400_151_task_taxonomy.py` — task fields, taxonomy tables, null cleanup, and publication-date backfill.
- `services/api/src/ge_api/db/tables/tasks.py` — nullable task domain and category projection.
- `services/api/src/ge_api/db/tables/task_taxonomy.py` — canonical terms, confirmed aliases, and review suggestions.
- `services/api/src/ge_api/services/task_taxonomy.py` — extraction, normalization, canonicalization, and near-match suggestions.
- `services/api/src/ge_api/services/bundles.py` — preserve separate raw domain/category values without family fallback.
- `services/api/src/ge_api/services/harbor_dataset_import.py` and `harbor_dataset_curate.py` — carry optional dataset fallback metadata into new envelopes.
- `services/api/src/ge_api/services/harbor_dataset_publish.py` — resolve both projections during every canonical import.
- `services/api/src/ge_api/services/task_taxonomy_backfill.py` — map local catalog evidence to existing benchmark-reference task rows and report decisions.
- `services/api/src/ge_api/cli.py` — dry-run/apply audit command.
- `services/api/src/ge_api/routers/tasks.py`, `schemas.py`, and `services/dataset_reads.py` — API filters, facets, nullable contracts, and current benchmark listing.
- `web/src/data/client.ts`, `dataset-client.ts`, and `hooks.ts` — nullable task taxonomy and generic facet clients.
- Benchmark/task React files — render and filter both fields without sector terminology.
- Focused API, service, migration, and web tests lock each boundary.

### Task 1: Add nullable task taxonomy and durable matching records

**Files:**
- Create: `services/api/migrations/versions/20260828_0400_151_task_taxonomy.py`
- Create: `services/api/src/ge_api/db/tables/task_taxonomy.py`
- Modify: `services/api/src/ge_api/db/tables/tasks.py:88-94,204-216`
- Modify: `services/api/src/ge_api/db/tables/__init__.py`
- Modify: `services/api/tests/test_constraints.py`
- Modify: `services/api/tests/test_migrations.py`

**Interfaces:**
- Consumes: migration head `150a1b2c3d4e` from the content-authority plan.
- Produces: `Task.domain: str | None` and `Task.category: str | None`.
- Produces: `TaskTaxonomyTerm(kind, normalized_key, canonical_label)` with composite primary key `(kind, normalized_key)` and unique `(kind, canonical_label)` display identity.
- Produces: `TaskTaxonomyAlias(kind, normalized_alias, canonical_key, created_by)` with a composite FK to a term in the same kind.
- Produces: `TaskTaxonomySuggestion(suggestion_id, kind, catalog_dataset_id, source_task_id, raw_value, normalized_value, proposed_key, reason)`.

- [ ] **Step 1: Write failing constraint and migration tests**

```python
async def test_task_taxonomy_is_nullable_and_namespaces_are_independent(
    session, users
) -> None:
    task = Task(
        org="example",
        name="missing-taxonomy",
        version=1,
        digest="sha256:" + "1" * 64,
        contributor_id=users["admin"],
        title="Missing taxonomy",
        domain=None,
        category=None,
    )
    session.add(task)
    session.add_all(
        [
            TaskTaxonomyTerm(
                kind="domain", normalized_key="research", canonical_label="Research"
            ),
            TaskTaxonomyTerm(
                kind="category", normalized_key="research", canonical_label="Research"
            ),
        ]
    )
    await session.flush()
    assert task.domain is None
    assert task.category is None
```

Add refusal tests for an invalid kind, an alias whose target term does not exist in the same kind, duplicate `(kind, normalized_alias)` aliases, and duplicate suggestion identities.

- [ ] **Step 2: Run the focused tests and confirm the schema is absent**

Run: `uv run pytest services/api/tests/test_constraints.py -k taxonomy services/api/tests/test_migrations.py -q`

Expected: FAIL because `tasks.domain` is required and the taxonomy tables/category column do not exist.

- [ ] **Step 3: Implement migration 151 and ORM tables**

Use closed database checks only for the discriminator, not for labels:

```python
revision = "151a1b2c3d4e"
down_revision = "150a1b2c3d4e"

KIND_CHECK = "kind IN ('domain','category')"


def upgrade() -> None:
    op.alter_column("tasks", "domain", nullable=True)
    op.add_column("tasks", sa.Column("category", sa.Text()))
    op.create_index("ix_tasks_category_state", "tasks", ["category", "state"])
    op.execute(
        "UPDATE tasks SET domain = NULL WHERE lower(trim(domain)) = 'uncategorized'"
    )
    op.create_table(
        "task_taxonomy_terms",
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("normalized_key", sa.Text(), nullable=False),
        sa.Column("canonical_label", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("kind", "normalized_key"),
        sa.UniqueConstraint("kind", "canonical_label", name="uq_taxonomy_label"),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
        sa.CheckConstraint(
            "length(normalized_key) > 0 AND length(canonical_label) > 0",
            name="text_nonempty",
        ),
    )
    op.create_table(
        "task_taxonomy_aliases",
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("normalized_alias", sa.Text(), nullable=False),
        sa.Column("canonical_key", sa.Text(), nullable=False),
        sa.Column(
            "created_by",
            sa.Text(),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("kind", "normalized_alias"),
        sa.ForeignKeyConstraint(
            ("kind", "canonical_key"),
            ("task_taxonomy_terms.kind", "task_taxonomy_terms.normalized_key"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
    )
    op.create_table(
        "task_taxonomy_suggestions",
        sa.Column(
            "suggestion_id",
            sa.Uuid(),
            primary_key=True,
            server_default=sa.func.gen_random_uuid(),
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("catalog_dataset_id", sa.Text(), nullable=False),
        sa.Column("source_task_id", sa.Text(), nullable=False),
        sa.Column("raw_value", sa.Text(), nullable=False),
        sa.Column("normalized_value", sa.Text(), nullable=False),
        sa.Column("proposed_key", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ("kind", "proposed_key"),
            ("task_taxonomy_terms.kind", "task_taxonomy_terms.normalized_key"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "kind",
            "catalog_dataset_id",
            "source_task_id",
            "normalized_value",
            "proposed_key",
            name="uq_taxonomy_suggestion",
        ),
        sa.CheckConstraint(KIND_CHECK, name="kind_closed"),
    )
    op.execute(
        "UPDATE canonical_dataset_publications SET source_published_at = CASE name "
        "WHEN 'apex-agents/apex-agents' THEN TIMESTAMPTZ '2026-01-14 15:14:34+00' "
        "WHEN 'gair/agencybench' THEN TIMESTAMPTZ '2026-01-19 10:43:31+00' END "
        "WHERE source_published_at IS NULL AND name IN "
        "('apex-agents/apex-agents','gair/agencybench')"
    )
```

The term table uses `(kind, normalized_key)` as its primary key and keeps `(kind, canonical_label)` unique. Alias uses `(kind, normalized_alias)` as its primary key and `ForeignKeyConstraint((kind, canonical_key), task_taxonomy_terms(kind, normalized_key), ondelete="RESTRICT")`. Suggestion has a UUID primary key, the same composite FK for `proposed_key`, and a uniqueness constraint across kind, dataset, task, normalized value, and proposed key.

Downgrade drops suggestion, alias, and term tables in that order, drops `ix_tasks_category_state` and `tasks.category`, fills null domains with `uncategorized`, then restores `tasks.domain NOT NULL`. It does not attempt to erase the two source dates because a downgrade cannot distinguish this backfill from a later authoritative correction.

- [ ] **Step 4: Run migration, constraint, and drift tests**

Run: `uv run pytest services/api/tests/test_constraints.py -k taxonomy services/api/tests/test_migrations.py -q`

Expected: PASS and one Alembic head `151a1b2c3d4e`.

- [ ] **Step 5: Commit**

```bash
git add services/api/migrations/versions/20260828_0400_151_task_taxonomy.py services/api/src/ge_api/db/tables/task_taxonomy.py services/api/src/ge_api/db/tables/tasks.py services/api/src/ge_api/db/tables/__init__.py services/api/tests/test_constraints.py services/api/tests/test_migrations.py
git commit -m "feat: add dynamic task domain and category schema"
```

### Task 2: Build the shared deterministic taxonomy extractor

**Files:**
- Create: `services/api/src/ge_api/services/task_taxonomy.py`
- Create: `services/api/tests/test_task_taxonomy.py`
- Modify: `services/api/src/ge_api/services/bundles.py:235-470`
- Modify: `services/api/tests/test_bundles.py`

**Interfaces:**
- Produces: `TaxonomyKind = Literal["domain", "category"]`.
- Produces: `TaxonomyCandidate(raw_value: str, source: str)`.
- Produces: `ExtractedTaxonomy(domain: TaxonomyCandidate | None, category: TaxonomyCandidate | None)`.
- Produces: `TaxonomySuggestionDecision(kind: TaxonomyKind, raw_value: str, normalized_value: str, proposed_key: str, proposed_label: str, reason: str, source: str)`.
- Produces: `ResolvedTaxonomy(domain: str | None, category: str | None, suggestions: tuple[TaxonomySuggestionDecision, ...])`.
- Produces: `normalize_taxonomy_key(value: str) -> str`.
- Produces: `extract_taxonomy(task: dict[str, object], dataset: dict[str, object] | None, readmes: Mapping[str, str], dataset_id: str | None) -> ExtractedTaxonomy`.
- Produces: `resolve_taxonomy(session: AsyncSession, extracted: ExtractedTaxonomy, *, catalog_dataset_id: str | None, source_task_id: str | None, persist: bool) -> ResolvedTaxonomy`.
- Produces: `set_taxonomy_alias(session: AsyncSession, *, kind: TaxonomyKind, alias: str, canonical_label: str, created_by: str) -> TaskTaxonomyAlias`.

- [ ] **Step 1: Write extraction and matching tests first**

```python
def test_domain_and_category_are_not_synonyms() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"domain": "Sports", "category": "Research"}},
        dataset=None,
        readmes={},
        dataset_id="gair/agencybench",
    )
    assert extracted.domain == TaxonomyCandidate("Sports", "task.metadata.domain")
    assert extracted.category == TaxonomyCandidate("Research", "task.metadata.category")


def test_cosmetic_variants_share_one_key() -> None:
    assert normalize_taxonomy_key(" Private-Equity ") == "private equity"
    assert normalize_taxonomy_key("private_equity") == "private equity"


def test_agencybench_legacy_upstream_domain_means_category() -> None:
    extracted = extract_taxonomy(
        task={"metadata": {"upstream_domain": "Research"}},
        dataset=None,
        readmes={},
        dataset_id="gair/agencybench",
    )
    assert extracted.domain is None
    assert extracted.category == TaxonomyCandidate(
        "Research", "task.metadata.upstream_domain:agencybench-category"
    )


def test_unmarked_prose_and_generic_tags_do_not_guess() -> None:
    extracted = extract_taxonomy(
        task={"task": {"keywords": ["sports", "research"]}},
        dataset=None,
        readmes={"README.md": "An NBA research task."},
        dataset_id="gair/agencybench",
    )
    assert extracted == ExtractedTaxonomy(domain=None, category=None)
```

Add tests for task-over-dataset precedence, `domain:`/`domain/` and `category:`/`category/` tags, `Domain:`/`Category:` README headings and two-column Markdown metadata tables, the known `Domain / task-id: prompt` converter prefix, a confirmed alias, stable first-seen canonical display, and a near-match suggestion that leaves the new label separate.

- [ ] **Step 2: Run the new service tests and confirm they fail**

Run: `uv run pytest services/api/tests/test_task_taxonomy.py services/api/tests/test_bundles.py -q`

Expected: FAIL because the shared extractor and nullable category projection are absent.

- [ ] **Step 3: Implement normalization and evidence precedence**

```python
_SEPARATORS = re.compile(r"[-_\s]+")


def normalize_taxonomy_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold().strip()
    return _SEPARATORS.sub(" ", normalized)
```

For each kind, select the first nonblank candidate in this exact order:

```python
sources = (
    f"task.metadata.{kind}",
    f"task.ge.{kind}",
    f"task.metadata.upstream_{kind}",
    f"dataset.{kind}",
    f"task.tags.{kind}",
    f"readme.heading.{kind}",
)
```

Route `gair/agencybench`'s legacy `metadata.upstream_domain` to category before applying the generic upstream-domain rule. Generic keywords are never classified; only field-marked tags are. README parsing accepts only explicit single-line headings or metadata-table keys. Free prose is retained as a missing-report evidence location, not a value.

- [ ] **Step 4: Implement term/alias resolution and suggestions**

Resolve each field independently. An exact term key wins, then an alias key. A new trustworthy raw value creates its own term only when `persist=True`; dry-run adds it to an in-memory proposed-term map. Compare new keys with existing same-kind terms using `difflib.SequenceMatcher`; ratios at or above `0.86` create a suggestion with reason `sequence_similarity:<ratio to 2 decimals>` but do not change the chosen new canonical label. Persist a suggestion only when both catalog dataset and source task identifiers are present; standalone ingest still resolves/creates terms but has no catalog identity to put on a suggestion row.

Change these fields on `BundleMetadata`, retaining its existing difficulty, tag, profile, app, image, and gate fields:

```python
summary: str | None = None
domain: TaxonomyCandidate | None = None
category: TaxonomyCandidate | None = None
```

Remove the `fallback_domain` argument and all `or "uncategorized"`/dataset-family behavior. Keep summary synthesis, but when no domain exists use `"<Title> is a benchmark containing N tasks."` rather than inserting a family label.

- [ ] **Step 5: Run extractor and bundle tests**

Run: `uv run pytest services/api/tests/test_task_taxonomy.py services/api/tests/test_bundles.py -q`

Expected: PASS; explicit category never lands in domain, and missing values remain `None`.

- [ ] **Step 6: Commit**

```bash
git add services/api/src/ge_api/services/task_taxonomy.py services/api/src/ge_api/services/bundles.py services/api/tests/test_task_taxonomy.py services/api/tests/test_bundles.py
git commit -m "feat: extract domain and category independently"
```

### Task 3: Carry taxonomy through curation and every ingest path

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_import.py:125-145`
- Modify: `services/api/src/ge_api/services/harbor_dataset_curate.py:587-625,811-905,990-1070`
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py:820-885,950-1010`
- Modify: `services/api/src/ge_api/services/bundles.py:535-680`
- Modify: `services/api/src/ge_api/services/review.py:560-605`
- Modify: `services/api/tests/test_harbor_dataset_curate.py`
- Modify: `services/api/tests/test_harbor_dataset_import.py`
- Modify: `services/api/tests/test_authoring_service.py`

**Interfaces:**
- Extends `DatasetRecord` with optional `domain: str | None = None` and `category: str | None = None`; old v1 manifests remain valid.
- Extends `prepare_bundle(storage: ObjectStorage, source_dir: Path, *, layered: bool = False, dataset: dict[str, object] | None = None, readmes: Mapping[str, str] | None = None, dataset_id: str | None = None) -> PreparedBundle`.
- Extends `PreparedBundle` with `catalog_dataset_id: str | None`; `prepare_bundle` copies its `dataset_id` argument into that field.
- `index_prepared_bundle()` resolves candidates through `resolve_taxonomy(session, extracted, catalog_dataset_id=prepared.catalog_dataset_id, source_task_id=metadata.qualified_name, persist=True)` before inserting a task row.

- [ ] **Step 1: Add failing canonical-import and authoring tests**

```python
async def test_index_projects_separate_dataset_fallbacks(
    session, bundle_storage, users, bundle_dir
) -> None:
    task_toml = bundle_dir / "task.toml"
    task_toml.write_text(task_toml.read_text().replace('category = "accounting"\n', ""))
    prepared = await prepare_bundle(
        bundle_storage,
        bundle_dir,
        dataset={"domain": "Healthcare", "category": "Analysis"},
        dataset_id="example/healthcare",
    )
    result = await index_prepared_bundle(
        session,
        Principal(user_id=users["admin"], role=Role.ADMIN),
        prepared,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )
    assert (result.task.domain, result.task.category) == ("Healthcare", "Analysis")


async def test_standalone_ingest_keeps_missing_taxonomy_null(
    session, bundle_storage, users, bundle_dir
) -> None:
    task_toml = bundle_dir / "task.toml"
    task_toml.write_text(task_toml.read_text().replace('category = "accounting"\n', ""))
    result = await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id=users["admin"], role=Role.ADMIN),
        bundle_dir,
    )
    assert result.task.domain is None
    assert result.task.category is None
```

Add a curator test proving explicit `Domain:` and `Category:` dataset README headings become optional dataset fallback fields in the emitted manifest without copying arbitrary README prose into task prompts.

- [ ] **Step 2: Run focused ingest tests and confirm failures**

Run: `uv run pytest services/api/tests/test_harbor_dataset_curate.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_authoring_service.py -q`

Expected: FAIL on missing manifest fields/category projection and the old fallback-domain signature.

- [ ] **Step 3: Extend the manifest's dataset metadata safely**

Read `[dataset].domain` and `[dataset].category` from the already-open descriptor. If absent, use `LocalManifestReader.read_manifest()` to probe only `README.md` and `<tasks_path>/README.md`; catch `_Refusal` as “no explicit README evidence” and never widen to arbitrary files. Parse only the heading/table forms from Task 2. Pass the resulting values into `DatasetRecord`.

Pass `manifest.dataset.model_dump(mode="python")`, the dataset ID, and task-local README text into `prepare_bundle`. The task's explicit evidence stays higher precedence than these fallbacks.

- [ ] **Step 4: Resolve canonical projections at the transaction boundary**

In `index_prepared_bundle`, before constructing `Task`, call:

```python
taxonomy = await resolve_taxonomy(
    session,
    ExtractedTaxonomy(
        domain=metadata.domain,
        category=metadata.category,
    ),
    catalog_dataset_id=prepared.catalog_dataset_id,
    source_task_id=metadata.qualified_name,
    persist=True,
)
```

Then write `domain=taxonomy.domain` and `category=taxonomy.category`. Canonical publication passes its dataset/source identifiers so suggestions are attributable. Review-published authored tasks use the same `index_prepared_bundle` path and therefore preserve both fields without a second implementation.

- [ ] **Step 5: Run all affected ingest tests**

Run: `uv run pytest services/api/tests/test_harbor_dataset_curate.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_authoring_service.py services/api/tests/test_bundles.py -q`

Expected: PASS, including immutable digest, mutation refusal, and replay tests.

- [ ] **Step 6: Commit**

```bash
git add services/api/src/ge_api/services/harbor_dataset_import.py services/api/src/ge_api/services/harbor_dataset_curate.py services/api/src/ge_api/services/harbor_dataset_publish.py services/api/src/ge_api/services/bundles.py services/api/src/ge_api/services/review.py services/api/tests/test_harbor_dataset_curate.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_authoring_service.py
git commit -m "feat: project taxonomy through every task ingest path"
```

### Task 4: Add idempotent local-catalog taxonomy audit and backfill

**Files:**
- Create: `services/api/src/ge_api/services/task_taxonomy_backfill.py`
- Create: `services/api/tests/test_task_taxonomy_backfill.py`
- Modify: `services/api/src/ge_api/cli.py:300-390,1980-2050`
- Modify: `services/api/tests/test_harbor_dataset_import_cli.py`

**Interfaces:**
- Produces: `backfill_task_taxonomy(session, *, catalog_root: Path, apply: bool) -> TaxonomyBackfillReport`.
- Produces report records with dataset/task identity, previous and proposed values, selected evidence source, candidate suggestions, and paths checked.
- Produces CLI: `ge-ingest dataset-taxonomy-backfill --catalog PATH --report-json PATH [--apply] --as-user USER`.
- Produces CLI: `ge-ingest dataset-taxonomy-alias-set {domain,category} ALIAS CANONICAL_LABEL --as-user USER`.
- Default mode is dry-run and performs no database mutation.

- [ ] **Step 1: Write dry-run/apply/idempotency tests**

```python
async def test_backfill_dry_run_and_apply_make_the_same_decisions(
    session, taxonomy_catalog, published_tasks
) -> None:
    dry = await backfill_task_taxonomy(
        session, catalog_root=taxonomy_catalog, apply=False
    )
    assert dry.changed == 2
    assert published_tasks[0].domain is None

    applied = await backfill_task_taxonomy(
        session, catalog_root=taxonomy_catalog, apply=True
    )
    assert applied.decisions == dry.decisions
    assert published_tasks[0].domain == "Sports"
    assert published_tasks[0].category == "Research"

    repeated = await backfill_task_taxonomy(
        session, catalog_root=taxonomy_catalog, apply=True
    )
    assert repeated.changed == 0
```

Add tests that contributed tasks are untouched, missing evidence reports `task.toml`, `dataset.toml`, and README paths, near matches persist suggestions only during apply, a README prose phrase matching an existing same-kind canonical term creates a review suggestion without filling the field, a broken catalog member maps to a reported error without updating that task, and no Git subprocess is called.

Add a service/CLI test that first applies a backfill to create the canonical `Research` category term, then confirms alias `research-work` to `Research`, reruns dry-run, and observes `research-work` resolving to the existing label without creating another term. Non-admin use returns exit 2, and an unknown canonical target returns exit 4 without writing an alias.

- [ ] **Step 2: Run the new tests and verify the service is absent**

Run: `uv run pytest services/api/tests/test_task_taxonomy_backfill.py services/api/tests/test_harbor_dataset_import_cli.py -q`

Expected: FAIL because the service and command do not exist.

- [ ] **Step 3: Implement catalog-to-publication mapping**

Load `catalog.json` with the digest-only loader from the first plan. For each active finished entry (`generated`, `runnable`, or `benchmark-faithful`), join all matching `CanonicalDatasetPublication.name == catalog_dataset_id` memberships to `Task`, restricted to `Task.provenance == BENCHMARK_REFERENCE`. Resolve each membership's source path as `catalog_root / definition.dataset_root / source_tasks_path / membership.source_task_id` using the same no-parent path rule as pipeline definitions.

Parse the task, dataset descriptor, task-local README, dataset-root README, and tasks-root README with Task 2's extractor. Do not read verifier files, instruction prose, solution files, or Git metadata.

When a field remains missing, normalize the retained README/description prose and search for whole-phrase occurrences of existing canonical terms in that same kind. Record each hit only as a suggestion with reason `readme_phrase_match:<relative path>`; never promote it to the task field. This is the deterministic audit treatment for free-form prose required by the spec.

- [ ] **Step 4: Implement deterministic JSON reporting and bounded apply**

The report has this stable top-level shape:

```json
{
  "apply": false,
  "datasets": [],
  "decisions": [],
  "missing": [],
  "suggestions": [],
  "changed": 0,
  "unchanged": 0,
  "errors": []
}
```

Sort datasets by catalog ID, decisions/missing by dataset then source task ID then kind, and suggestions by kind then normalized value. In apply mode, update at most 250 task rows per transaction batch and upsert terms/suggestions with PostgreSQL `ON CONFLICT DO NOTHING`. Never write canonical task membership, bundle, manifest, publication, or envelope rows.

- [ ] **Step 5: Add the admin-only CLI command**

Parse exact arguments:

```python
taxonomy = sub.add_parser(
    "dataset-taxonomy-backfill",
    help="Audit or backfill benchmark task domain/category from the local catalog.",
)
taxonomy.add_argument("--catalog", type=Path, default=None)
taxonomy.add_argument("--report-json", type=Path, required=True)
taxonomy.add_argument("--apply", action="store_true")
taxonomy.add_argument("--as-user", default=DEFAULT_OWNER)

alias = sub.add_parser(
    "dataset-taxonomy-alias-set",
    help="Confirm one domain/category alias to an existing canonical term.",
)
alias.add_argument("kind", choices=("domain", "category"))
alias.add_argument("alias")
alias.add_argument("canonical_label")
alias.add_argument("--as-user", default=DEFAULT_OWNER)
```

Authenticate as admin before opening the catalog. Write canonical JSON plus one trailing newline to `--report-json`; print aggregate counts only, never task prompt text. Alias confirmation calls `set_taxonomy_alias`, which normalizes both strings, requires the target same-kind term to exist, upserts the alias, and records the admin user ID.

- [ ] **Step 6: Run service and CLI tests**

Run: `uv run pytest services/api/tests/test_task_taxonomy_backfill.py services/api/tests/test_harbor_dataset_import_cli.py -q`

Expected: PASS and byte-identical decision arrays between dry-run and apply.

- [ ] **Step 7: Commit**

```bash
git add services/api/src/ge_api/services/task_taxonomy_backfill.py services/api/src/ge_api/cli.py services/api/tests/test_task_taxonomy_backfill.py services/api/tests/test_harbor_dataset_import_cli.py
git commit -m "feat: add benchmark taxonomy audit and backfill"
```

### Task 5: Expose independent filters, facets, and current benchmark publications

**Files:**
- Modify: `services/api/src/ge_api/schemas.py:119-155,604-640`
- Modify: `services/api/src/ge_api/routers/tasks.py:80-290`
- Modify: `services/api/src/ge_api/services/dataset_reads.py:75-120`
- Modify: `services/api/src/ge_api/routers/datasets.py:64-100`
- Modify: `services/api/tests/test_task_facets_api.py`
- Modify: `services/api/tests/test_dataset_reads_api.py`
- Modify: `services/api/openapi.json`

**Interfaces:**
- `TaskRead.domain: str | None`, `TaskRead.category: str | None`.
- `GET /tasks` accepts nullable `domain` and `category`; both predicates are ANDed.
- `TaskFacetField` contains `DOMAIN`, `CATEGORY`, and existing `DIFFICULTY`.
- `GET /tasks/facets` accepts optional `dataset_id`; nulls are omitted from values and retained in `total`.
- `GET /datasets` returns only the newest publication per canonical `name`; `GET /datasets/{dataset_id}` keeps every historical publication addressable.

- [ ] **Step 1: Add failing API tests**

```python
async def test_domain_and_category_filters_compose_with_and(client, corpus) -> None:
    response = await client.get(
        "/tasks",
        params={
            "domain": "Sports",
            "category": "Research",
            "visibility": "benchmark",
        },
        headers=as_user(READER),
    )
    assert {(row["domain"], row["category"]) for row in response.json()["items"]} == {
        ("Sports", "Research")
    }


async def test_category_facets_are_dataset_scoped_and_omit_nulls(
    client, agency_publication
) -> None:
    response = await client.get(
        "/tasks/facets",
        params={"field": "category", "dataset_id": agency_publication.dataset_id},
        headers=as_user(READER),
    )
    assert response.json()["values"] == [
        {"value": "Code", "count": 5},
        {"value": "Research", "count": 5},
        {"value": "Backend", "count": 3},
        {"value": "MCP", "count": 1},
    ]
```

Add a dataset read test with two `gair/agencybench` publications: list returns the newer one once, detail routes return both IDs, and total counts distinct benchmark names.

- [ ] **Step 2: Run API tests and confirm category/current behavior fails**

Run: `uv run pytest services/api/tests/test_task_facets_api.py services/api/tests/test_dataset_reads_api.py -q`

Expected: FAIL on category schema/filtering and duplicate benchmark cards.

- [ ] **Step 3: Implement query and facet contracts**

Add category alongside domain:

```python
if domain:
    conditions.append(Task.domain == domain)
if category:
    conditions.append(Task.category == category)
```

For facets, use the closed enum to select the column and add `dataset_membership_filter(dataset_id)` when provided. Keep benchmark visibility, caller visibility, and non-superseded predicates. Continue grouping only non-null values.

- [ ] **Step 4: Make the dataset index one row per benchmark name**

Use a windowed subquery with deterministic ordering:

```python
ranked = sa.select(
    CanonicalDatasetPublication.dataset_id,
    sa.func.row_number()
    .over(
        partition_by=CanonicalDatasetPublication.name,
        order_by=(
            CanonicalDatasetPublication.created_at.desc(),
            CanonicalDatasetPublication.dataset_id.desc(),
        ),
    )
    .label("position"),
).subquery()
```

Join `position == 1` into both count and page queries. Do not delete or hide historical detail URLs.

- [ ] **Step 5: Regenerate OpenAPI and run focused tests**

Run: `uv run python services/api/scripts/export_openapi.py`

Run: `uv run pytest services/api/tests/test_task_facets_api.py services/api/tests/test_dataset_reads_api.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add services/api/src/ge_api/schemas.py services/api/src/ge_api/routers/tasks.py services/api/src/ge_api/services/dataset_reads.py services/api/src/ge_api/routers/datasets.py services/api/tests/test_task_facets_api.py services/api/tests/test_dataset_reads_api.py services/api/openapi.json
git commit -m "feat: expose domain and category benchmark facets"
```

### Task 6: Replace sector UI with domain and category

**Files:**
- Modify: `web/src/contracts/index.ts:315-365`
- Modify: `web/src/data/client.ts:300-335,550-590`
- Modify: `web/src/data/dataset-client.ts:260-575`
- Modify: `web/src/data/dataset-client.test.ts`
- Modify: `web/src/data/hooks.ts:90-120,400-435`
- Modify: `web/src/app/(app)/benchmarks/[id]/page.tsx`
- Modify: `web/src/app/(app)/benchmarks/[id]/benchmark-detail.tsx`
- Modify: `web/src/app/(app)/benchmarks/[id]/benchmark-detail.test.tsx`
- Modify: `web/src/app/(app)/benchmarks/benchmarks-index.tsx`
- Modify: `web/src/app/(app)/benchmarks/benchmarks-index.test.tsx`
- Modify: `web/src/app/(app)/tasks/page.tsx`
- Modify: `web/src/app/(app)/tasks/page.test.tsx`
- Modify: `web/src/app/(app)/tasks/[id]/inspect/task-inspector.tsx`
- Modify: `web/src/app/(app)/tasks/[id]/inspect/task-inspector.test.tsx`

**Interfaces:**
- `CorpusTask.domain` and `.category` are `string | null`.
- `CorpusQuery` accepts `domain?: string` and `category?: string`.
- Produces generic `TaxonomyFacet`/`TaxonomyFacets` and `fetchBenchmarkTaxonomyFacets(datasetId, field, userId, signal)` for field `domain | category`.
- Benchmark detail accepts `initialDomain` and `initialCategory`; legacy `sector` query input maps to domain only.

- [ ] **Step 1: Update client and component tests first**

```typescript
expect(fetch).toHaveBeenCalledWith(
  expect.stringContaining("domain=Sports&category=Research"),
  expect.objectContaining({ method: "GET" }),
);
expect(screen.getByRole("group", { name: "Domains" })).toBeInTheDocument();
expect(screen.getByRole("group", { name: "Categories" })).toBeInTheDocument();
expect(screen.queryByText("Uncategorized")).not.toBeInTheDocument();
```

Add tests that a null domain/category omits its chip, selecting both facet rows sends both query parameters, `?sector=Sports` initializes only the domain compatibility state, generated navigation uses `domain`, task rows show separate Domain and Category columns, and source dates remain immediately above descriptions on Apex/Agency cards.

- [ ] **Step 2: Run the focused web suite and confirm the old sector model fails**

Run: `cd web && pnpm test -- dataset-client.test.ts benchmark-detail.test.tsx benchmarks-index.test.tsx page.test.tsx task-inspector.test.tsx`

Expected: FAIL on required domain strings, sector-only types, and absent category UI.

- [ ] **Step 3: Update wire contracts and generic facet data access**

```typescript
domain: z.string().min(1).nullable(),
category: z.string().min(1).nullable(),
```

Map both into task summaries/corpus tasks. Add category to query keys and URL parameters. Replace `SectorFacet` with:

```typescript
export type TaxonomyField = "domain" | "category";
export interface TaxonomyFacet {
  readonly value: string;
  readonly taskCount: number;
}
export interface TaxonomyFacets {
  readonly items: readonly TaxonomyFacet[];
  readonly total: number;
}
```

Fetch `/tasks/facets?field=<field>&dataset_id=<id>` for real publications. Keep the derived-corpus walk, but skip null values and tally the requested field.

- [ ] **Step 4: Render independent controls and nullable task metadata**

In the server page, resolve compatibility in this order:

```tsx
const initialDomain = search.domain ?? search.sector ?? "";
const initialCategory = search.category ?? "";
```

Benchmark detail keeps separate state and renders two labeled groups. Its task query includes both nonblank values, giving AND behavior from the API. Replace all user-facing “sector” copy, variables, comments, query keys, and generated URLs with “domain”; retain only the one compatibility read above.

Task tables/details render:

```tsx
{task.domain ? <Chip>Domain · {task.domain}</Chip> : null}
{task.category ? <Chip>Category · {task.category}</Chip> : null}
```

- [ ] **Step 5: Run web tests, types, lint, and build**

Run: `cd web && pnpm test && pnpm type-check && pnpm lint && pnpm build`

Expected: PASS with no rendered `Sector` label and no `sector` identifier outside the compatibility query read/test.

- [ ] **Step 6: Commit**

```bash
git add web/src/contracts/index.ts web/src/data/client.ts web/src/data/dataset-client.ts web/src/data/dataset-client.test.ts web/src/data/hooks.ts web/src/app/'(app)'/benchmarks/'[id]'/page.tsx web/src/app/'(app)'/benchmarks/'[id]'/benchmark-detail.tsx web/src/app/'(app)'/benchmarks/'[id]'/benchmark-detail.test.tsx web/src/app/'(app)'/benchmarks/benchmarks-index.tsx web/src/app/'(app)'/benchmarks/benchmarks-index.test.tsx web/src/app/'(app)'/tasks/page.tsx web/src/app/'(app)'/tasks/page.test.tsx web/src/app/'(app)'/tasks/'[id]'/inspect/task-inspector.tsx web/src/app/'(app)'/tasks/'[id]'/inspect/task-inspector.test.tsx
git commit -m "feat: show independent benchmark domain and category"
```

### Task 7: Backfill, verify dates, and reimport corrected AgencyBench

**Files:**
- Modify locally, do not stage in this repository: `.notes/vision/knowledge/temporal/README.md`
- Modify operational source only: `/home/dave/HDD14TB/datasets/harbor-datasets/agencybench/tasks/dataset.toml`

**Interfaces:**
- Consumes: both implementation plans and migration head `151a1b2c3d4e`.
- Produces: reviewed dry-run and applied taxonomy reports, visible Apex/Agency dates, a corrected AgencyBench publication, and a retained Temporal run.

- [ ] **Step 1: Run the complete repository gate once**

Run: `make contracts check-py`

Run: `cd web && pnpm test && pnpm type-check && pnpm lint && pnpm build`

Expected: all commands exit 0 and Alembic reports exactly one head.

- [ ] **Step 2: Apply migrations and create the dry-run taxonomy report**

```bash
cd /home/dave/Projects/general-environments/services/api
uv run alembic upgrade head

cd /home/dave/Projects/general-environments
uv run ge-ingest dataset-taxonomy-backfill \
  --catalog /home/dave/HDD14TB/datasets/harbor-datasets \
  --report-json /tmp/ge-task-taxonomy-dry-run.json \
  --as-user dev-admin
```

Inspect aggregate counts plus every `missing` and `suggestions` record. Confirm no proposed domain/category is a dataset family, `Uncategorized`, a rubric label, or verifier-only text.

- [ ] **Step 3: Apply the exact decisions and compare reports**

```bash
uv run ge-ingest dataset-taxonomy-backfill \
  --catalog /home/dave/HDD14TB/datasets/harbor-datasets \
  --report-json /tmp/ge-task-taxonomy-applied.json \
  --apply \
  --as-user dev-admin
```

Use `jq -S '.decisions'` on both files and verify the arrays are byte-identical. Run the apply command a second time to `/tmp/ge-task-taxonomy-repeat.json`; expected `changed` is `0`.

- [ ] **Step 4: Verify Apex Agents and AgencyBench source dates**

Run this read-only SQL:

```sql
SELECT name, source_published_at
FROM canonical_dataset_publications
WHERE name IN ('apex-agents/apex-agents', 'gair/agencybench')
ORDER BY name, created_at;
```

Expected: Apex rows with a previously missing date show `2026-01-14 15:14:34+00`; AgencyBench rows with a previously missing date show `2026-01-19 10:43:31+00`.

- [ ] **Step 5: Advance only the corrected AgencyBench dataset publication version**

Apply this operational source change without editing any task prompt, verifier, rubric, solution, or task digest:

```diff
 [dataset]
 name = "gair/agencybench"
-version = "1.0.0"
+version = "1.0.1"
```

Verify the local progress-list record remains `readiness: "runnable"`, `task_count: 14`, `manifest_path: "agencybench/tasks/dataset.toml"`, and pinned upstream revision `ea9008235da1864d00380f56e48c18270e84518c`.

- [ ] **Step 6: Sync and start corrected AgencyBench through Temporal**

```bash
cd /home/dave/Projects/general-environments
uv run ge-ingest dataset-pipeline-sync \
  --catalog /home/dave/HDD14TB/datasets/harbor-datasets \
  --as-user dev-admin
AGENCY_RUN_OUTPUT="$(uv run ge-ingest dataset-pipeline-start \
  e9700fb9-eac2-54d4-ab34-377a8e744186 \
  --as-user dev-admin)"
printf '%s\n' "$AGENCY_RUN_OUTPUT"
GE_AGENCY_RUN_ID="$(printf '%s\n' "$AGENCY_RUN_OUTPUT" | sed -n 's/^run_id=//p')"
test -n "$GE_AGENCY_RUN_ID"
```

Capture the printed `run_id`; do not start a second run while it is active.

- [ ] **Step 7: Verify the corrected publication and current-reference cutover**

Run read-only queries proving:

```bash
psql "${GE_API_DATABASE_URL/+asyncpg/}" \
  -v run_id="$GE_AGENCY_RUN_ID" \
  -c "SELECT run_id, status, stage, task_total, failure_total, replay_verified,
             publication_dataset_id, manifest_digest
      FROM dataset_pipeline_runs
      WHERE run_id = :'run_id'::uuid"

psql "${GE_API_DATABASE_URL/+asyncpg/}" \
  -c "SELECT dataset_id, name, version, source_published_at, created_at
      FROM canonical_dataset_publications
      WHERE name = 'gair/agencybench'
      ORDER BY created_at DESC, dataset_id DESC"
```

Expected: the run is `succeeded/complete`, `task_total = 14`, `failure_total = 0`, and `replay_verified = true`; the newest AgencyBench publication is version `1.0.1` with the source date, while the old dataset ID remains present. `GET /datasets` returns the new ID once and both historical detail URLs still return 200.

- [ ] **Step 8: Verify product behavior in the browser**

Open `/benchmarks` and the new AgencyBench detail page. Confirm dates render above descriptions, Domain and Category are independent facet rows, selecting one of each narrows with AND, missing values show no fake chip, and AgencyBench instructions do not display verifier rubric/ground-truth content.

- [ ] **Step 9: Update the local knowledge README**

Document the exact taxonomy dry-run/apply commands, report shape, missing-value policy, AgencyBench version/run/publication IDs, retained envelope path, and verification results in `.notes/vision/knowledge/temporal/README.md`. Leave `.notes` unstaged for the user-owned notes checkout.

- [ ] **Step 10: Commit only repository corrections discovered during rollout**

If rollout exposed a repository bug, add only the exact repository source/test files that fix it and commit with a message naming the invariant. Do not stage `.gitignore`, `.notes`, the local dataset tree, `/tmp` reports, envelopes, credentials, or database artifacts. If rollout needed no repository correction, this step makes no commit.
