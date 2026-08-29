---
okf_summary_path: okf/datasets/dataset-taxonomy-publication.md
---

> **OKF summary:** [`okf/datasets/dataset-taxonomy-publication.md`](../../../okf/datasets/dataset-taxonomy-publication.md)
> This legacy document remains the complete reference until migration is verified.

# Canonical Dataset Publication Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Publish an already-converted canonical Harbor dataset through native content-addressed object storage and one atomic Postgres dataset/task/component projection, with deterministic replay, conflict, failure, cancellation, CLI, and real GCS/Postgres acceptance behavior.

**Architecture:** Keep `HarborDatasetImporter.import_harbor_dataset(manifest_location, expected_digest, dry_run=False)` as the external validation/snapshot boundary, but replace its positional snapshot tuple with a typed `ValidatedDatasetImport`. Split bundle storage preparation from relational indexing, then implement a focused `PostgresDatasetPublisher` that performs a locked read-only precheck, verified manifest/task/component uploads, and one lock-reacquiring publication transaction. Store canonical identity, ordered membership, and reviewed component bindings in extension tables while retaining the existing `datasets.content_hash` suite-hash meaning and existing `ingest_bundle` callers.

**Tech Stack:** Python 3.12, asyncio, Pydantic v2, SQLAlchemy 2 async ORM, PostgreSQL advisory locks and deferred constraint triggers, Alembic, `ObjectStorage` (`LocalFileStorage`/native `GcsStorage`), pytest, argparse CLI, FastAPI.

---

## Scope and non-negotiable constraints

- Base the work on exact clean commit `199f4f99b466c888672e1b220f267f9567616df4` and migration head `118b1c2d3e4f`.
- M2 imports canonical bytes only. It must not construct or execute a source adapter, converter, Git client, Docker client, Temporal client, or arbitrary HTTP client.
- M2 supports only manifest apps that resolve to one existing active approved `catalog_app` component with the exact reviewed tree digest. Private app creation and durable import-attempt reports are M3. The 20-item stratified and full 480-task APEX publications are M4.
- Upload exact canonical manifest bytes with `put_bytes`, task/component trees through `put_dir_layered`, and standalone inventory objects through a streaming expected-digest `put_file`; reject every receipt whose digest or size differs from the V1 declaration.
- Sequential exact replay returns `duplicate` before any storage call or relational write. Concurrent exact imports may both upload idempotently, but exactly one relational publication wins and the other returns `duplicate`.
- A publication transaction sets a 30-second lock timeout, reacquires dataset/task/component advisory locks in deterministic order, re-attests identity and reviewed components, indexes all prepared bundles, inserts the legacy dataset plus all extension rows, and commits once.
- No provider URL, bucket, key, generation, or signed capability is stored in the manifest identity or canonical Postgres tables.
- Snapshot cleanup remains fail-closed: cleanup failure must not be converted into `accepted` or `duplicate`.
- Preserve the current `ingest_bundle(session, storage, principal, source_dir, layered=False, forked_from_digest=None, provenance=None)` signature defaults and every caller. The split must retain current return values, object bytes, exception types, task version allocation, provenance/visibility triggers, and validity-gate writes.
- Keep human-authored production additions at or below 1,800 lines; 2,000 is a hard stop. Tests and the generated migration are measured separately.
- Use a unique database name for every implementation/review/acceptance run. Do not run `dropdb`, `DELETE`, `TRUNCATE`, or GCS deletion commands. Content-addressed acceptance objects and acceptance databases remain as immutable evidence.

## File map

### Create

- `services/api/migrations/versions/20260825_0100_116_canonical_dataset_publication.py` — migration `116a1b2c3d4e`, descending directly from `118b1c2d3e4f`; creates the three extension tables, exact composite constraints, and deferred raw-SQL integrity triggers.
- `services/api/src/ge_api/db/tables/canonical_datasets.py` — ORM mappings for canonical publication identity, ordered task membership, and known reviewed-component binding.
- `services/api/src/ge_api/services/harbor_dataset_publish.py` — Postgres publisher, deterministic advisory locks, component resolution, receipt verification, replay/conflict classification, and atomic publication.
- `services/api/tests/harbor_dataset_test_support.py` — reusable canonical fixture builder, recording/failing storage adapters, publisher/session factories, and row snapshots used by M2 tests.
- `services/api/tests/test_harbor_dataset_apps.py` — exact known-component success and unknown/unapproved/superseded/ambiguous/digest-mismatch refusal tests.
- `services/api/tests/test_harbor_dataset_constraints.py` — direct-SQL malformed publication/order/digest/component-binding tests.
- `services/api/tests/test_z_harbor_dataset_concurrency.py` — true independent-connection identical/conflicting publication races; the `test_z_` name keeps committed concurrency evidence after migration round-trip tests in the same unique run database.

### Modify

- `services/api/src/ge_api/db/tables/harbor.py:288-320` — replace legacy `(name, content_hash)` uniqueness with nulls-not-distinct `(name, version, content_hash)` so distinct canonical versions may reuse an unchanged task set, and add `(dataset_id, name, version)` uniqueness for the exact projection FK; legacy `_upsert_dataset` lookup behavior remains unchanged.
- `services/api/src/ge_api/db/tables/catalog.py:195-256` — add `(component_id, digest)` uniqueness required by exact reviewed-component FKs.
- `services/api/src/ge_api/db/tables/__init__.py:14-177` — export the three canonical mappings.
- `packages/ge-core/src/ge_core/ports/storage.py:34-65` — add streaming `put_file(source, expected_digest, content_type)` to the shared storage interface.
- `packages/ge-core/src/ge_core/adapters/local_storage.py:148-173, 303-366` and `packages/ge-core/src/ge_core/adapters/gcs_storage.py:322-380` — expose their existing streamed file-staging behavior through `put_file` with pre/post digest and size verification.
- `packages/ge-core/tests/test_object_storage_contract.py` and `packages/ge-core/tests/test_gcs_storage.py` — shared Local/fake-GCS streaming file, replay, mismatch, and mutation tests.
- `services/api/src/ge_api/services/bundles.py:390-581` — introduce `PreparedBundle`, `prepare_bundle`, and `index_prepared_bundle`; retain `ingest_bundle` as their compatibility composition.
- `services/api/src/ge_api/services/harbor_dataset_import.py:17-38, 93-104, 317-327, 707-865` — introduce typed task/component/standalone-object snapshot records, preserve exact manifest bytes/digest, and pass one `ValidatedDatasetImport` to the publisher.
- `services/api/src/ge_api/cli.py:72-78, 181-258, 770-828` — enable canonical write mode with configured `build_object_storage`, admin resolution through `session_scope`, and `PostgresDatasetPublisher`; retain rejecting dry-run wiring.
- `services/api/tests/test_bundles.py:136-175, 401-426` — prove split/composed behavior equivalence and existing-caller compatibility.
- `services/api/tests/test_harbor_dataset_import.py:30-165, append after current line 1421` — use typed publisher spies and add the ticket-named direct import/replay/conflict/atomicity tests.
- `services/api/tests/test_harbor_dataset_import_cli.py:33-166` — retain M1 dry-run isolation and add normal canonical write wiring/result tests.
- `services/api/tests/test_migrations.py:41-82, insert before current line 1636` — assert exact parent/head, upgrade/schema parity, and lossless downgrade refusal.
- `services/api/tests/test_startup.py:34-70` — prove API startup and canonical CLI publisher both consume the configured storage factory rather than a test-only adapter.

## Outcome vocabulary

`PostgresDatasetPublisher` returns these transient M2 reports; none is durable until M3:

| Condition | `ImportReport.status` | Diagnostic code |
|---|---|---|
| First complete publication | `accepted` | none |
| Exact sequential/concurrent replay | `duplicate` | none |
| Same canonical identity, different manifest | `refused` | `identity_conflict` |
| Occupied Harbor task identity without the declared digest | `refused` | `task_identity_conflict` |
| No single active approved reviewed app/component | `unsupported` | `unsupported_app_definition` |
| Active reviewed component exists but exact digest/binding is absent or ambiguous | `refused` | `reviewed_component_conflict` |
| Any manifest/task/component upload receipt differs | `refused` | `publication_conflict` |
| Storage raises before publication | exception propagates after zero relational writes | no terminal report |
| Post-upload relational statement/commit fails | exception propagates after rollback | no terminal report |
| Caller cancellation | cancellation propagates | no terminal report |

## Required unique-database preamble

Before the first PostgreSQL-backed pytest command in each fresh task shell, run this exact function and call it with that task number (for example, `p116_use_unique_db 4`). Reuse that database only within the current task; a later task or rerun calls the function again and receives a new name.

```bash
set -o pipefail
p116_use_unique_db() {
  local task_number="$1"
  export P116_TASK_DB="ge_test_p116_m2_t${task_number}_$(date +%Y%m%d%H%M%S)_$$"
  createdb -h localhost -U ge "$P116_TASK_DB"
  export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_TASK_DB"
}
```

Expected: `createdb` exits 0 and `GE_API_TEST_DATABASE_URL` names a database that did not exist before this task. Keep it as evidence; never destructively reset or clean it.

### Task 1: Add canonical extension schema and raw-SQL integrity

**Files:**
- Create: `services/api/src/ge_api/db/tables/canonical_datasets.py`
- Create: `services/api/migrations/versions/20260825_0100_116_canonical_dataset_publication.py`
- Create: `services/api/tests/test_harbor_dataset_constraints.py`
- Modify: `services/api/src/ge_api/db/tables/harbor.py:299-320`
- Modify: `services/api/src/ge_api/db/tables/catalog.py:204-256`
- Modify: `services/api/src/ge_api/db/tables/__init__.py:14-177`
- Modify: `services/api/tests/test_migrations.py:1636-1660`

- [ ] **Step 1: Write the failing ORM and migration-parent tests**

Add imports for `CanonicalDatasetPublication`, `CanonicalDatasetTask`, and `CanonicalDatasetComponent`, then add:

```python
def test_canonical_dataset_migration_descends_from_ratified_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "migrations"))
    revision = ScriptDirectory.from_config(config).get_revision("116a1b2c3d4e")

    assert revision is not None
    assert revision.down_revision == "118b1c2d3e4f"
    assert ScriptDirectory.from_config(config).get_heads() == ["116a1b2c3d4e"]


def test_canonical_dataset_models_name_exact_extension_tables() -> None:
    assert CanonicalDatasetPublication.__tablename__ == "canonical_dataset_publications"
    assert CanonicalDatasetTask.__tablename__ == "canonical_dataset_tasks"
    assert CanonicalDatasetComponent.__tablename__ == "canonical_dataset_components"
```

- [ ] **Step 2: Run the tests to verify the causal RED**

Run:

```bash
set -o pipefail
export P116_SCHEMA_DB=ge_test_p116_m2_schema_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_SCHEMA_DB"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_SCHEMA_DB"
uv run pytest services/api/tests/test_migrations.py::test_canonical_dataset_migration_descends_from_ratified_head services/api/tests/test_harbor_dataset_constraints.py::test_canonical_dataset_models_name_exact_extension_tables -q
```

Expected: collection fails because `ge_api.db.tables` does not export `CanonicalDatasetPublication`. This is causal because the first required schema type is absent on the base; do not proceed to implementation unless this exact missing-type failure is observed.

- [ ] **Step 3: Add the ORM mappings and exact parent uniqueness**

Create `canonical_datasets.py` with these complete mappings. In `Dataset.__table_args__`, replace the unnamed `(name, content_hash)` constraint with named `uq_datasets_name_version_content_hash` over `(name, version, content_hash)` using `postgresql_nulls_not_distinct=True`, then add `uq_datasets_id_name_version`. Add `uq_registry_components_id_digest` to `RegistryComponent.__table_args__`, then export all three mappings from `db/tables/__init__.py`. Keep legacy `_upsert_dataset` querying `(name, content_hash)` so its current idempotent behavior does not change.

```python
from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from ge_api.db.base import Base, created_at, digest_check


class CanonicalDatasetPublication(Base):
    __tablename__ = "canonical_dataset_publications"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("dataset_id", "name", "version"),
            ("datasets.dataset_id", "datasets.name", "datasets.version"),
            name="fk_canonical_publication_legacy_projection",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "name",
            "version",
            "source_revision_kind",
            "source_revision_value",
            name="uq_canonical_dataset_identity",
        ),
        sa.CheckConstraint(
            "source_revision_kind IN ('git_commit','release','sha256','opaque')",
            name="source_revision_kind_closed",
        ),
        sa.CheckConstraint(
            "manifest_format = 'ge.harbor-dataset-manifest/v1'",
            name="manifest_format_v1",
        ),
        sa.CheckConstraint(
            "length(name) > 0 AND length(version) > 0 "
            "AND length(source_revision_value) > 0 "
            "AND length(converter_name) > 0 AND length(converter_version) > 0 "
            "AND length(harbor_version) > 0 AND length(source_upstream) > 0 "
            "AND length(license_expression) > 0",
            name="canonical_publication_text_nonempty",
        ),
        sa.CheckConstraint(
            "source_upstream LIKE 'https://%' OR source_upstream LIKE 'urn:%'",
            name="source_upstream_absolute",
        ),
        sa.CheckConstraint(
            "(license_expression = 'UNKNOWN' AND license_source IS NULL) OR "
            "(license_expression <> 'UNKNOWN' AND "
            "(license_source LIKE 'https://%' OR license_source LIKE 'urn:%'))",
            name="license_source_coherent",
        ),
        sa.CheckConstraint(
            "converter_source_commit IS NULL OR converter_source_commit ~ '^[0-9a-f]{40}$'",
            name="converter_commit_shape",
        ),
        sa.CheckConstraint(
            "harbor_source_commit IS NULL OR harbor_source_commit ~ '^[0-9a-f]{40}$'",
            name="harbor_commit_shape",
        ),
        digest_check("manifest_digest"),
        digest_check("converter_mapping_digest"),
        digest_check("source_digest"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("datasets.dataset_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_revision_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_revision_value: Mapped[str] = mapped_column(sa.Text, nullable=False)
    manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    manifest_format: Mapped[str] = mapped_column(sa.Text, nullable=False)
    converter_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    converter_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    converter_source_commit: Mapped[str | None] = mapped_column(sa.Text)
    converter_mapping_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_source_commit: Mapped[str | None] = mapped_column(sa.Text)
    source_upstream: Mapped[str] = mapped_column(sa.Text, nullable=False)
    source_digest: Mapped[str | None] = mapped_column(sa.Text)
    license_expression: Mapped[str] = mapped_column(sa.Text, nullable=False)
    license_source: Mapped[str | None] = mapped_column(sa.Text)
    notices: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    created_by: Mapped[str] = mapped_column(
        sa.Text, sa.ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = created_at()


class CanonicalDatasetTask(Base):
    __tablename__ = "canonical_dataset_tasks"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("task_id", "task_digest"),
            ("tasks.task_id", "tasks.digest"),
            name="fk_canonical_dataset_task_exact",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "dataset_id", "source_task_id", name="uq_canonical_task_source"
        ),
        sa.UniqueConstraint(
            "dataset_id", "harbor_name", name="uq_canonical_task_harbor"
        ),
        sa.UniqueConstraint("dataset_id", "bundle_path", name="uq_canonical_task_path"),
        sa.CheckConstraint("ordinal >= 0", name="canonical_task_ordinal_nonnegative"),
        sa.CheckConstraint(
            "length(source_task_id) > 0 AND length(harbor_name) > 0 "
            "AND length(bundle_path) > 0",
            name="canonical_task_text_nonempty",
        ),
        sa.CheckConstraint(
            "step_count > 0 AND criterion_count >= 0", name="canonical_task_counts"
        ),
        sa.CheckConstraint(
            "verifier_environment_mode IN ('separate','shared')",
            name="verifier_environment_mode_closed",
        ),
        sa.CheckConstraint(
            "environment_type IN ('docker','non_docker')",
            name="environment_type_closed",
        ),
        digest_check("task_digest"),
        digest_check("bundle_manifest_digest"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    ordinal: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    source_task_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    harbor_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    bundle_path: Mapped[str] = mapped_column(sa.Text, nullable=False)
    task_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    task_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    bundle_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    step_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    verifier_environment_mode: Mapped[str] = mapped_column(sa.Text, nullable=False)
    environment_type: Mapped[str] = mapped_column(sa.Text, nullable=False)
    criterion_count: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    dimensions: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)
    app_identities: Mapped[list[str]] = mapped_column(ARRAY(sa.Text), nullable=False)


class CanonicalDatasetComponent(Base):
    __tablename__ = "canonical_dataset_components"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ("component_id", "component_digest"),
            ("registry_components.component_id", "registry_components.digest"),
            name="fk_canonical_dataset_component_exact",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "length(app_identity) > 0 AND length(app_slug) > 0 AND length(app_version) > 0",
            name="canonical_component_text_nonempty",
        ),
        sa.CheckConstraint(
            "component_digest <> layer_manifest_digest",
            name="canonical_component_distinct_digests",
        ),
        digest_check("component_digest"),
        digest_check("layer_manifest_digest"),
    )

    dataset_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("canonical_dataset_publications.dataset_id", ondelete="CASCADE"),
        primary_key=True,
    )
    app_identity: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    app_slug: Mapped[str] = mapped_column(sa.Text, nullable=False)
    app_version: Mapped[str] = mapped_column(sa.Text, nullable=False)
    component_id: Mapped[UUID] = mapped_column(sa.Uuid, nullable=False)
    component_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
    layer_manifest_digest: Mapped[str] = mapped_column(sa.Text, nullable=False)
```

- [ ] **Step 4: Add the migration with raw constraints and deferred closure checks**

Create revision `116a1b2c3d4e` with `down_revision = "118b1c2d3e4f"`. Drop `uq_datasets_name_content_hash`, create nulls-not-distinct `uq_datasets_name_version_content_hash`, add the two exact referenced unique constraints, mirror every extension ORM column/constraint, and create these complete deferred trigger functions after the tables:

```sql
CREATE FUNCTION validate_canonical_dataset_membership() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  target_dataset uuid;
  expected_count integer;
  actual_count integer;
  min_ordinal integer;
  max_ordinal integer;
BEGIN
  target_dataset := CASE WHEN TG_OP = 'DELETE' THEN OLD.dataset_id ELSE NEW.dataset_id END;
  SELECT task_count INTO expected_count FROM datasets WHERE dataset_id = target_dataset;
  SELECT count(*), min(ordinal), max(ordinal)
    INTO actual_count, min_ordinal, max_ordinal
    FROM canonical_dataset_tasks WHERE dataset_id = target_dataset;
  IF expected_count IS NULL OR actual_count <> expected_count
     OR (actual_count > 0 AND (min_ordinal <> 0 OR max_ordinal <> actual_count - 1)) THEN
    RAISE EXCEPTION 'canonical dataset membership must be complete and densely ordered'
      USING ERRCODE = '23514';
  END IF;
  RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END $$;
CREATE CONSTRAINT TRIGGER trg_canonical_dataset_membership_publication
AFTER INSERT OR UPDATE ON canonical_dataset_publications
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_dataset_membership();
CREATE CONSTRAINT TRIGGER trg_canonical_dataset_membership_tasks
AFTER INSERT OR UPDATE OR DELETE ON canonical_dataset_tasks
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_dataset_membership();

CREATE FUNCTION validate_canonical_component_binding() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NOT EXISTS (
    SELECT 1
      FROM registry_components component
      JOIN catalog_apps app ON app.app_id = component.app_id
     WHERE component.component_id = NEW.component_id
       AND component.digest = NEW.component_digest
       AND component.kind::text = 'catalog_app'
       AND component.review_state::text = 'approved'
       AND component.superseded_by_component_id IS NULL
       AND app.review_state::text = 'approved'
       AND app.slug = NEW.app_slug
       AND app.version = NEW.app_version
  ) THEN
    RAISE EXCEPTION 'canonical component must bind one active approved catalog app'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER trg_canonical_component_binding
AFTER INSERT OR UPDATE ON canonical_dataset_components
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
EXECUTE FUNCTION validate_canonical_component_binding();
```

The downgrade must first raise `cannot downgrade: canonical dataset publications exist` when the publication table is nonempty; otherwise it drops all three constraint triggers, both trigger functions, the three extension tables, and the exact-reference constraints in reverse dependency order, then restores legacy `uq_datasets_name_content_hash`. It must not alter legacy dataset rows.

- [ ] **Step 5: Write direct-SQL tests for every load-bearing constraint**

Use one helper that inserts a valid user, dataset, task, gate, approved app/component, publication, component binding, and membership inside the test fixture transaction. Parameterize mutations so each case flushes or commits its nested transaction and asserts SQLSTATE `23503`, `23505`, or `23514`:

```python
@pytest.mark.parametrize(
    "case",
    [
        "canonical_identity_duplicate",
        "manifest_digest_malformed",
        "source_revision_kind_open",
        "manifest_format_open",
        "legacy_name_version_mismatch",
        "membership_gap",
        "membership_duplicate_source_task",
        "task_digest_mismatch",
        "component_digest_mismatch",
        "component_unapproved",
        "component_superseded",
        "component_wrong_slug",
    ],
)
async def test_raw_sql_rejects_malformed_canonical_dataset_publication(
    session: AsyncSession, users: dict[str, str], case: str
) -> None:
    fixture = await insert_valid_canonical_projection(session, users["admin"])

    with pytest.raises(sa.exc.IntegrityError) as caught:
        async with session.begin_nested():
            await apply_invalid_canonical_mutation(session, fixture, case)
            await session.flush()
            await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))

    assert caught.value.orig.sqlstate in {"23503", "23505", "23514"}


async def test_distinct_dataset_versions_may_reuse_one_legacy_content_hash(
    session: AsyncSession,
) -> None:
    first = Dataset(
        name="fixture/versioned",
        org="fixture",
        version="1",
        content_hash="same",
        task_count=0,
        harbor_payload={},
    )
    second = Dataset(
        name="fixture/versioned",
        org="fixture",
        version="2",
        content_hash="same",
        task_count=0,
        harbor_payload={},
    )
    session.add_all([first, second])
    await session.flush()

    assert first.dataset_id != second.dataset_id
```

Define `CanonicalSqlFixture`, `insert_valid_canonical_projection`, and `apply_invalid_canonical_mutation` above the test in the same file. Each mutation issues one explicit SQL statement for its named case; the helper raises `AssertionError(case)` for any unrecognized case so a misspelling cannot silently pass.

- [ ] **Step 6: Run schema tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_migrations.py::test_canonical_dataset_migration_descends_from_ratified_head services/api/tests/test_migrations.py::test_exactly_one_alembic_head services/api/tests/test_migrations.py::test_schema_matches_models -q
```

Expected: all selected tests pass; Alembic reports one head, `116a1b2c3d4e`.

- [ ] **Step 7: Commit the schema slice**

```bash
git add services/api/migrations/versions/20260825_0100_116_canonical_dataset_publication.py services/api/src/ge_api/db/tables/canonical_datasets.py services/api/src/ge_api/db/tables/harbor.py services/api/src/ge_api/db/tables/catalog.py services/api/src/ge_api/db/tables/__init__.py services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_migrations.py
git commit -m "feat(api): add canonical dataset publication schema"
```

### Task 2: Add streamed file writes and split bundle preparation from indexing

**Files:**
- Modify: `packages/ge-core/src/ge_core/ports/storage.py:34-65`
- Modify: `packages/ge-core/src/ge_core/adapters/local_storage.py:148-173, 303-366`
- Modify: `packages/ge-core/src/ge_core/adapters/gcs_storage.py:322-380`
- Modify: `packages/ge-core/tests/test_object_storage_contract.py`
- Modify: `packages/ge-core/tests/test_gcs_storage.py`
- Modify: `services/api/src/ge_api/services/bundles.py:390-581`
- Modify: `services/api/tests/test_bundles.py:136-175, 401-426`
- Modify: `services/api/tests/test_new_task_authoring.py:350-390`
- Modify: `services/api/tests/test_fork.py:470-510`

- [ ] **Step 1: Write failing shared streaming-file contract tests**

Add the same contract assertions to the Local and fake-GCS storage suites:

```python
async def test_put_file_streams_expected_digest_and_replays(
    storage: ObjectStorage, tmp_path: Path
) -> None:
    source = tmp_path / "evidence.bin"
    source.write_bytes(b"ticket-116-streamed-evidence\n")
    expected = digest_bytes(source.read_bytes())

    first = await storage.put_file(
        source,
        expected_digest=expected,
        content_type="application/octet-stream",
    )
    replay = await storage.put_file(
        source,
        expected_digest=expected,
        content_type="application/octet-stream",
    )

    assert first.digest == expected
    assert first.size_bytes == source.stat().st_size
    assert replay == first
    assert await storage.get_bytes(expected) == source.read_bytes()


async def test_put_file_refuses_wrong_expected_digest(
    storage: ObjectStorage, tmp_path: Path
) -> None:
    source = tmp_path / "evidence.bin"
    source.write_bytes(b"ticket-116-streamed-evidence\n")

    with pytest.raises(ValueError, match="expected digest"):
        await storage.put_file(source, expected_digest="sha256:" + "0" * 64)

    assert [digest async for digest in storage.iter_digests()] == []
```

In the fake-GCS suite, pause immediately before `upload_from_filename`, mutate the source, and assert `put_file` raises `ValueError("staged source changed")` without acknowledging a receipt.

- [ ] **Step 2: Run storage contract tests to verify RED**

```bash
set -o pipefail
uv run pytest packages/ge-core/tests/test_object_storage_contract.py packages/ge-core/tests/test_gcs_storage.py -q -k 'put_file'
```

Expected: collection or execution fails because `ObjectStorage`, `LocalFileStorage`, and `GcsStorage` do not expose `put_file`.

- [ ] **Step 3: Add the minimal streamed expected-digest interface**

Add this method to `ObjectStorage`:

```python
async def put_file(
    self,
    source: Path,
    *,
    expected_digest: str,
    content_type: str | None = None,
) -> StoredObject:
    """Stream one verified regular file into CAS at its expected SHA-256."""
    ...
```

`LocalFileStorage.put_file` hashes the source, refuses a digest mismatch before publication, copies through a temporary file, rehashes the staged copy, atomically creates the CAS path, and returns its exact size/content type. `GcsStorage.put_file` computes `(digest, size)` off-loop, refuses a mismatch, then calls the existing `_put_staged_file(expected_digest, source, size, content_type)` so generation-zero replay and post-upload size verification remain authoritative. Neither implementation reads the complete source into memory. Add signature-compatible `put_file` methods to the three full storage fakes in `test_new_task_authoring.py` and `test_fork.py`; each raises `AssertionError("put_file is not expected in this test")` so the protocol remains complete without hiding a new call.

- [ ] **Step 4: Run storage contracts to verify GREEN**

```bash
set -o pipefail
uv run pytest packages/ge-core/tests/test_object_storage_contract.py packages/ge-core/tests/test_gcs_storage.py -q
```

Expected: all Local and fake-GCS object-storage contracts pass, including wrong-digest, mutation, and exact replay cases.

- [ ] **Step 5: Write failing split and compatibility tests**

Add a local recording adapter before the tests, then compare the composed entry point with explicit phases in separate rolled-back fixture transactions:

```python
class RecordingStorage:
    def __init__(self, delegate: ObjectStorage) -> None:
        self.delegate = delegate
        self.calls: list[str] = []
        self.receipts: list[StoredObject] = []

    async def put_bytes(
        self, data: bytes, *, content_type: str | None = None
    ) -> StoredObject:
        self.calls.append("put_bytes")
        receipt = await self.delegate.put_bytes(data, content_type=content_type)
        self.receipts.append(receipt)
        return receipt

    async def put_file(
        self,
        source: Path,
        *,
        expected_digest: str,
        content_type: str | None = None,
    ) -> StoredObject:
        self.calls.append("put_file")
        receipt = await self.delegate.put_file(
            source,
            expected_digest=expected_digest,
            content_type=content_type,
        )
        self.receipts.append(receipt)
        return receipt

    async def put_dir(self, source: Path) -> StoredObject:
        self.calls.append("put_dir")
        receipt = await self.delegate.put_dir(source)
        self.receipts.append(receipt)
        return receipt

    async def put_dir_layered(self, source: Path) -> StoredObject:
        self.calls.append("put_dir_layered")
        receipt = await self.delegate.put_dir_layered(source)
        self.receipts.append(receipt)
        return receipt

    def __getattr__(self, name: str) -> object:
        return getattr(self.delegate, name)


@pytest.fixture
def recording_storage(bundle_storage: ObjectStorage) -> RecordingStorage:
    return RecordingStorage(bundle_storage)


async def test_prepare_and_index_match_ingest_bundle_behavior(
    session: AsyncSession,
    bundle_storage: ObjectStorage,
    bundle_dir: Path,
    users: dict[str, str],
) -> None:
    principal = Principal(users["contributor"], Role.CONTRIBUTOR, "Contributor")

    prepared = await prepare_bundle(bundle_storage, bundle_dir, layered=True)
    split = await index_prepared_bundle(
        session,
        principal,
        prepared,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
    )

    assert prepared.digest == harbor_content_digest(bundle_dir)
    assert prepared.archive_digest == split.archive_digest
    assert split.task.digest == prepared.digest
    assert split.task.provenance is TaskProvenance.BENCHMARK_REFERENCE
    assert split.gate.task_id == split.task.task_id


async def test_ingest_bundle_remains_the_compatible_composition(
    session: AsyncSession,
    recording_storage: RecordingStorage,
    bundle_dir: Path,
    users: dict[str, str],
) -> None:
    principal = Principal(users["contributor"], Role.CONTRIBUTOR, "Contributor")

    result = await ingest_bundle(
        session, recording_storage, principal, bundle_dir, layered=True
    )

    assert recording_storage.calls == ["put_dir_layered"]
    assert result.digest == harbor_content_digest(bundle_dir)
    assert result.archive_digest == recording_storage.receipts[0].digest
```

Also retain focused assertions for `TaskIdentityInAuthoring`, exact replay, version allocation, superseding, and validity-gate contents through the unchanged `ingest_bundle` call.

- [ ] **Step 6: Run the split tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 2
uv run pytest services/api/tests/test_bundles.py -q -k 'prepare_and_index or compatible_composition'
```

Expected: collection fails with `ImportError: cannot import name 'PreparedBundle'` (or `prepare_bundle`) from `ge_api.services.bundles`.

- [ ] **Step 7: Add the minimal phase types and move, rather than duplicate, indexing code**

Define `PreparedBundle` immediately after `IngestResult`, then make `ingest_bundle` the compatibility wrapper. `index_prepared_bundle` contains the existing code from the first task lock through `_write_gate`, replacing local `metadata`, `digest`, and `stored` variables with fields from `prepared`.

```python
@dataclass(frozen=True, slots=True)
class PreparedBundle:
    metadata: BundleMetadata
    digest: str
    stored: StoredObject

    @property
    def archive_digest(self) -> str:
        return self.stored.digest


async def prepare_bundle(
    storage: ObjectStorage,
    source_dir: Path,
    *,
    layered: bool = False,
) -> PreparedBundle:
    metadata = parse_bundle(source_dir)
    digest = harbor_content_digest(source_dir)
    stored = (
        await storage.put_dir_layered(source_dir)
        if layered
        else await storage.put_dir(source_dir)
    )
    return PreparedBundle(metadata=metadata, digest=digest, stored=stored)


async def index_prepared_bundle(
    session: AsyncSession,
    principal: Principal,
    prepared: PreparedBundle,
    *,
    forked_from_digest: str | None = None,
    provenance: TaskProvenance | None = None,
) -> IngestResult:
    metadata = prepared.metadata
    digest = prepared.digest
    stored = prepared.stored
    await lock_task_identity(session, metadata.org, metadata.name)
    if forked_from_digest is not None:
        occupied = await session.scalar(
            sa.select(Task.task_id)
            .where(Task.org == metadata.org, Task.name == metadata.name)
            .limit(1)
        )
        if occupied is not None:
            raise TaskIdentityInAuthoring(
                f"task identity {metadata.qualified_name!r} is unavailable"
            )
    open_new_draft = await session.scalar(
        sa.select(sa.literal(True)).where(
            sa.exists().where(
                TaskDraft.org == metadata.org,
                TaskDraft.name == metadata.name,
                TaskDraft.base_task_id.is_(None),
                ~sa.exists().where(
                    Task.source_draft_revision_id == TaskDraft.current_revision_id,
                ),
            )
        )
    )
    if open_new_draft:
        raise TaskIdentityInAuthoring(
            f"task identity {metadata.qualified_name!r} has an open new-task draft"
        )
    existing = await session.scalar(sa.select(Task).where(Task.digest == digest))
    if existing is not None:
        gate = await session.get(ValidityGateResult, existing.task_id)
        if gate is None:
            gate = await _write_gate(session, existing, metadata)
        return IngestResult(
            task=existing,
            digest=digest,
            archive_digest=stored.digest,
            size_bytes=stored.size_bytes,
            created=False,
            gate=gate,
        )
    next_version = (
        await session.scalar(
            sa.select(sa.func.coalesce(sa.func.max(Task.version), 0) + 1).where(
                Task.org == metadata.org, Task.name == metadata.name
            )
        )
    ) or 1
    task = Task(
        org=metadata.org,
        name=metadata.name,
        version=next_version,
        digest=digest,
        archive_digest=stored.digest,
        contributor_id=principal.user_id,
        title=metadata.title,
        summary=metadata.summary,
        domain=metadata.domain,
        difficulty=metadata.difficulty,
        tags=metadata.tags,
        profile_version=metadata.profile_version,
        task_format_version=metadata.task_format_version,
        has_structured_prompt=metadata.has_structured_prompt,
        has_golden_trajectory=metadata.has_golden_trajectory,
        app_slugs=metadata.app_slugs,
        forked_from_digest=forked_from_digest,
        **({} if provenance is None else {"provenance": provenance}),
    )
    session.add(task)
    await session.flush()
    if next_version > 1:
        await session.execute(
            sa.update(Task)
            .where(
                Task.org == metadata.org,
                Task.name == metadata.name,
                Task.version == next_version - 1,
            )
            .values(superseded_by_task_id=task.task_id)
        )
    gate = await _write_gate(session, task, metadata)
    return IngestResult(
        task=task,
        digest=digest,
        archive_digest=stored.digest,
        size_bytes=stored.size_bytes,
        created=True,
        gate=gate,
    )


async def ingest_bundle(
    session: AsyncSession,
    storage: ObjectStorage,
    principal: Principal,
    source_dir: Path,
    *,
    layered: bool = False,
    forked_from_digest: str | None = None,
    provenance: TaskProvenance | None = None,
) -> IngestResult:
    prepared = await prepare_bundle(storage, source_dir, layered=layered)
    return await index_prepared_bundle(
        session,
        principal,
        prepared,
        forked_from_digest=forked_from_digest,
        provenance=provenance,
    )
```

Add `StoredObject` to the existing `ge_core.ports.storage` import. The shown `index_prepared_bundle` body is the complete moved indexing path; do not retain a second copy in `ingest_bundle` and do not change any branch, message, default, or exception.

- [ ] **Step 8: Run focused and existing-caller tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_bundles.py services/api/tests/test_corpus_ingest.py services/api/tests/test_fork.py services/api/tests/test_authoring_service.py -q
```

Expected: all selected tests pass, including every existing `ingest_bundle` caller.

- [ ] **Step 9: Commit storage and bundle seams**

```bash
git add packages/ge-core/src/ge_core/ports/storage.py packages/ge-core/src/ge_core/adapters/local_storage.py packages/ge-core/src/ge_core/adapters/gcs_storage.py packages/ge-core/tests/test_object_storage_contract.py packages/ge-core/tests/test_gcs_storage.py services/api/src/ge_api/services/bundles.py services/api/tests/test_bundles.py services/api/tests/test_new_task_authoring.py services/api/tests/test_fork.py
git commit -m "feat(storage): stream verified files into CAS"
```

### Task 3: Replace positional snapshots with `ValidatedDatasetImport`

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_import.py:17-38, 93-104, 317-327, 725-865`
- Modify: `services/api/tests/test_harbor_dataset_import.py:119-165 and publisher-spy cases`

- [ ] **Step 1: Write a failing typed-publisher contract test**

Use a capturing publisher and non-dry-run import; assert task/component records cannot be confused by tuple position:

```python
async def test_publisher_receives_one_typed_validated_dataset_import(
    tmp_path: Path,
) -> None:
    root = _copy_dataset(tmp_path)
    captured: list[object] = []

    class CapturingPublisher:
        async def publish(self, validated: object) -> object:
            captured.append(validated)
            return harbor_dataset_module().ImportReport(
                "accepted",
                MANIFEST_DIGEST,
                "ge.harbor-dataset-manifest/v1",
                (
                    "fixture/ticket116-minimal",
                    "1.0.0",
                    "sha256",
                    "38e55cd12418088f565b565776363c05646a8c8662590f1c3f507b947c53b5ea",
                ),
                1,
                0,
                (),
            )

    module = harbor_dataset_module()
    importer = module.HarborDatasetImporter(
        principal=_admin(),
        reader=module.LocalManifestReader(),
        publisher=CapturingPublisher(),
        limits=module.ImportLimits(),
    )
    report = await importer.import_harbor_dataset(
        module.ManifestLocation(root), MANIFEST_DIGEST
    )

    validated = captured[0]
    assert report.status == "accepted"
    assert isinstance(validated, module.ValidatedDatasetImport)
    assert validated.manifest_bytes == (root / MANIFEST_NAME).read_bytes()
    assert validated.manifest_digest == MANIFEST_DIGEST
    assert [item.record.ordinal for item in validated.tasks] == [0]
    assert validated.tasks[0].snapshot.name == "minimal-no-app"
    assert validated.components == ()
    assert [item.record.kind for item in validated.objects] == ["evidence"]
    assert (
        validated.objects[0].snapshot.read_bytes()
        == (
            root
            / "objects/sha256/2d/89/2d8968973950b9c4bc3ca7ddcd59427205499371d6c2613505c840b9e9858cdb"
        ).read_bytes()
    )
```

- [ ] **Step 2: Run the test to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 3
uv run pytest services/api/tests/test_harbor_dataset_import.py::test_publisher_receives_one_typed_validated_dataset_import -q
```

Expected: FAIL because the current importer calls `publish(manifest, tuple(snapshots))` and `ValidatedDatasetImport` is absent.

- [ ] **Step 3: Define typed aggregate records before the publisher protocol and populate them**

Add these definitions immediately before `DatasetPublisher`:

```python
@dataclass(frozen=True, slots=True)
class ValidatedTaskSnapshot:
    record: TaskRecord
    snapshot: Path


@dataclass(frozen=True, slots=True)
class ValidatedComponentSnapshot:
    record: AppRecord
    snapshot: Path


@dataclass(frozen=True, slots=True)
class ValidatedObjectSnapshot:
    record: ObjectRecord
    snapshot: Path


@dataclass(frozen=True, slots=True)
class ValidatedDatasetImport:
    manifest: HarborDatasetManifestV1
    manifest_bytes: bytes
    manifest_digest: str
    tasks: tuple[ValidatedTaskSnapshot, ...]
    components: tuple[ValidatedComponentSnapshot, ...]
    objects: tuple[ValidatedObjectSnapshot, ...]


class DatasetPublisher(Protocol):
    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
        raise NotImplementedError


class RejectingDatasetPublisher:
    async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
        del validated
        raise AssertionError("dataset publisher is unreachable during dry run")
```

Add `LocalManifestReader.snapshot_object` beside `read_object`. It reopens the deterministic object key through directory descriptors, copies one regular file through the existing capped `_copy_file`, verifies the copied digest/size, and returns only the private snapshot path:

```python
def snapshot_object(
    self,
    root_fd: int,
    record: ObjectRecord,
    object_root: Path,
    limits: ImportLimits,
    job: _JobCounters,
) -> Path:
    hexdigest = record.digest.removeprefix("sha256:")
    parts = ("objects", "sha256", hexdigest[:2], hexdigest[2:4], hexdigest)
    parent_fd = self._open_directory(root_fd, parts[:-1])
    target = object_root / hexdigest
    try:
        path_stat = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
        entry = self._copy_file(
            parent_fd,
            parts[-1],
            target,
            f"objects/{hexdigest}",
            path_stat,
            _JobCounters(),
            job,
            limits,
        )
    finally:
        os.close(parent_fd)
    if entry.digest != record.digest or entry.size != record.size_bytes:
        raise _Refusal("member_replaced")
    return target
```

In `import_harbor_dataset`, replace `snapshots: list[Path]` with separately typed lists, append immediately after each successful `_validate_*_snapshot`, and publish exactly once:

```python
validated_tasks: list[ValidatedTaskSnapshot] = []
validated_components: list[ValidatedComponentSnapshot] = []
validated_objects: list[ValidatedObjectSnapshot] = []
covered_digests: set[str] = set()

validated_tasks.append(ValidatedTaskSnapshot(record=task, snapshot=snapshot.path))
covered_digests.add(task.bundle_manifest_digest)
covered_digests.update(
    entry.digest for entry in snapshot.entries if entry.digest is not None
)

validated_components.append(
    ValidatedComponentSnapshot(record=app, snapshot=snapshot.path)
)
covered_digests.add(app.component.layer_manifest_digest)
covered_digests.update(
    entry.digest for entry in snapshot.entries if entry.digest is not None
)

object_root = await _offload(
    lambda: Path(tempfile.mkdtemp(prefix="objects-", dir=snapshot_root))
)
for record in manifest.objects:
    if record.digest not in covered_digests:
        object_snapshot = await _offload(
            partial(
                self._reader.snapshot_object,
                root_fd,
                record,
                object_root,
                self._limits,
                job,
            )
        )
        validated_objects.append(
            ValidatedObjectSnapshot(record=record, snapshot=object_snapshot)
        )

return await self._publisher.publish(
    ValidatedDatasetImport(
        manifest=manifest,
        manifest_bytes=raw,
        manifest_digest=digest,
        tasks=tuple(validated_tasks),
        components=tuple(validated_components),
        objects=tuple(validated_objects),
    )
)
```

Do not expose `_Snapshot.entries` or mutable lists to the publisher; M1 has already re-derived and validated every declared identity before constructing this aggregate.

- [ ] **Step 4: Run the importer suite to verify GREEN and dry-run compatibility**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_import_cli.py -q
```

Expected: all M1 tests and the new typed contract test pass; dry run still never calls the publisher.

- [ ] **Step 5: Commit the typed boundary**

```bash
git add services/api/src/ge_api/services/harbor_dataset_import.py services/api/tests/test_harbor_dataset_import.py
git commit -m "refactor(api): type validated dataset publication input"
```

### Task 4: Add deterministic locks and approved-component preflight

**Files:**
- Create: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Create: `services/api/tests/harbor_dataset_test_support.py`
- Create: `services/api/tests/test_harbor_dataset_apps.py`

- [ ] **Step 1: Write the ticket-named known-app success test and refusal matrix**

First define the reusable fixture result and builder in `harbor_dataset_test_support.py`. The builder starts from the checked-in M1 fixture, adds one exact component tree and object declarations, and emits fresh canonical manifest bytes:

```python
@dataclass(frozen=True, slots=True)
class CanonicalFixture:
    root: Path
    manifest_digest: str


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _write_object(root: Path, data: bytes) -> str:
    digest = _sha256(data)
    hexdigest = digest.removeprefix("sha256:")
    target = root / "objects/sha256" / hexdigest[:2] / hexdigest[2:4] / hexdigest
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return digest


def write_acceptance_fixture(root: Path) -> CanonicalFixture:
    source = Path(__file__).parent / "data/harbor-dataset-v1"
    shutil.copytree(source, root)
    manifest_path = root / "harbor-dataset-manifest.v1.json"
    document = json.loads(manifest_path.read_bytes())
    component_root = root / "components/secret-app"
    component_root.mkdir(parents=True)
    payload = b"ticket116 reviewed component fixture\n"
    (component_root / "component.txt").write_bytes(payload)
    blob_digest = _write_object(root, payload)
    layer_bytes = encode_layer_manifest(
        [
            LayerEntry(
                path="component.txt",
                digest=blob_digest,
                size=len(payload),
                mode=0o644,
            )
        ]
    )
    layer_digest = _write_object(root, layer_bytes)
    component_digest = directory_digest(component_root)
    app = {
        "component": {
            "digest": component_digest,
            "kind": "catalog_app",
            "layer_manifest_digest": layer_digest,
            "path": "components/secret-app",
            "resources": {
                "file_count": 1,
                "logical_bytes": len(payload),
                "max_file_bytes": len(payload),
            },
        },
        "definition": {
            "args": ["serve"],
            "command": "secret-app",
            "credentials": [],
            "description": "Ticket 116 reviewed app fixture",
            "image_ref": None,
            "install_lines": ["pip install secret-app==1.0.0"],
            "is_stateful": False,
            "license_expression": "MIT",
            "name": "Secret App",
            "seed_data_digest": None,
            "source_commit": "1" * 40,
            "source_repo_url": "https://example.invalid/secret-app.git",
            "state_dump_command": None,
            "state_dump_path": None,
            "tools": [],
            "transport": "stdio",
            "url": None,
        },
        "identity": "secret-app",
        "slug": "secret-app",
        "version": "1.0.0",
    }
    document["apps"] = [app]
    document["tasks"][0]["app_identities"] = [app["identity"]]
    document["objects"].extend(
        [
            {
                "content_type": None,
                "digest": blob_digest,
                "kind": "blob",
                "size_bytes": len(payload),
            },
            {
                "content_type": "application/vnd.ge.layer-manifest+json",
                "digest": layer_digest,
                "kind": "layered_manifest",
                "size_bytes": len(layer_bytes),
            },
        ]
    )
    document["objects"].sort(key=lambda item: item["digest"])
    raw = rfc8785.dumps(document) + b"\n"
    manifest_path.write_bytes(raw)
    return CanonicalFixture(root=root, manifest_digest=_sha256(raw))
```

Import `dataclass`, `hashlib`, `json`, `shutil`, `Path`, pinned `rfc8785`, `LayerEntry`, `encode_layer_manifest`, and `directory_digest` at the top of the support module. Define pytest fixtures `canonical_app_fixture`, `canonical_app_import`, and `canonical_two_task_import` below this builder; each fixture runs the real `HarborDatasetImporter` with a capturing publisher to obtain `ValidatedDatasetImport`, never constructs it by hand. The two-task builder copies the task directory, changes `[task].name`, re-derives Harbor/tree/layer/resource declarations, appends ordinal 1, and re-sorts object declarations.

Then add the component resolution tests:

```python
async def test_known_app_resolves_by_reviewed_component_digest(
    session: AsyncSession,
    users: dict[str, str],
    canonical_app_import: ValidatedDatasetImport,
) -> None:
    approved = await insert_reviewed_component(
        session,
        users["admin"],
        canonical_app_import.components[0].record,
        app_state=SecurityReviewState.APPROVED,
        component_state=SecurityReviewState.APPROVED,
    )
    publisher = publisher_for_session(session, users["admin"])

    resolved = await publisher.precheck(canonical_app_import)

    assert resolved.duplicate is False
    assert resolved.components[0].component_id == approved.component_id
    assert resolved.components[0].component_digest == approved.digest


@pytest.mark.parametrize(
    "case,expected_status,expected_code",
    [
        ("unknown", "unsupported", "unsupported_app_definition"),
        ("app_unapproved", "unsupported", "unsupported_app_definition"),
        ("component_unapproved", "unsupported", "unsupported_app_definition"),
        ("superseded", "unsupported", "unsupported_app_definition"),
        ("ambiguous", "refused", "reviewed_component_conflict"),
        ("digest_mismatch", "refused", "reviewed_component_conflict"),
    ],
)
async def test_component_resolution_refuses_before_upload(
    session: AsyncSession,
    users: dict[str, str],
    canonical_app_import: ValidatedDatasetImport,
    case: str,
    expected_status: str,
    expected_code: str,
) -> None:
    storage = RecordingStorage(valid_storage())
    await seed_component_case(session, users["admin"], canonical_app_import, case)
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    with pytest.raises(PublicationRefused) as caught:
        await publisher.precheck(canonical_app_import)

    assert caught.value.status == expected_status
    assert caught.value.code == expected_code
    assert storage.calls == []
    assert await canonical_publication_count(session) == 0


@pytest.mark.parametrize("conflict_field", ["bundle_digest", "bundle_manifest_digest"])
async def test_existing_task_identity_or_archive_conflict_refuses_before_upload(
    session: AsyncSession,
    users: dict[str, str],
    canonical_import: ValidatedDatasetImport,
    conflict_field: str,
) -> None:
    await seed_conflicting_task(
        session, users["admin"], canonical_import, conflict_field
    )
    storage = RecordingStorage(valid_storage())
    publisher = publisher_for_session(session, users["admin"], storage=storage)

    with pytest.raises(PublicationRefused) as caught:
        await publisher.precheck(canonical_import)

    assert caught.value.code == "task_identity_conflict"
    assert storage.calls == []
```

`ambiguous` seeds two active approved components with the same catalog app slug/version and the declared digest; the resolver must reject cardinality other than one rather than selecting by row order.

- [ ] **Step 2: Run app tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 4
uv run pytest services/api/tests/test_harbor_dataset_apps.py -q
```

Expected: collection fails because `ge_api.services.harbor_dataset_publish.PostgresDatasetPublisher` does not exist.

- [ ] **Step 3: Implement lock keys, typed precheck results, and exact component resolution**

Define all types before the publisher class:

```python
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CatalogApp,
    CanonicalDatasetPublication,
    RegistryComponent,
    Task,
)
from ge_api.services.bundles import lock_task_identity
from ge_api.services.harbor_dataset_import import (
    ImportDiagnostic,
    ImportReport,
    ValidatedDatasetImport,
)
from ge_core.models.catalog import ComponentKind, SecurityReviewState
from ge_core.ports.identity import Principal
from ge_core.ports.storage import ObjectStorage, StoredObject

SessionScope = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True, slots=True)
class ResolvedComponent:
    app_identity: str
    app_slug: str
    app_version: str
    component_id: UUID
    component_digest: str
    layer_manifest_digest: str


@dataclass(frozen=True, slots=True)
class PublicationPrecheck:
    duplicate: bool
    components: tuple[ResolvedComponent, ...]


class PublicationRefused(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        status: Literal["refused", "unsupported"] = "refused",
        kind: Literal["dataset", "task", "app", "storage", "database"] = "dataset",
    ) -> None:
        self.code = code
        self.status = status
        self.kind = kind
        super().__init__(code)
```

Implement lock acquisition in this exact order:

```python
async def _advisory_lock(session: AsyncSession, identity: str) -> None:
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": identity},
    )


async def _lock_publication_identities(
    session: AsyncSession, validated: ValidatedDatasetImport
) -> None:
    dataset = validated.manifest.dataset
    revision = dataset.source_revision
    await _advisory_lock(
        session,
        f"ge:dataset:{dataset.name}:{dataset.version}:{revision.kind}:{revision.value}",
    )
    for item in sorted(validated.tasks, key=lambda value: value.record.harbor_name):
        org, separator, name = item.record.harbor_name.partition("/")
        if separator != "/" or not org or not name:
            raise PublicationRefused("task_identity_conflict", kind="task")
        await lock_task_identity(session, org, name)
    for item in sorted(validated.components, key=lambda value: value.record.identity):
        await _advisory_lock(session, f"ge:component:{item.record.identity}")
```

Add the complete locked classifier and publisher constructor/precheck below the lock helpers:

```python
async def _classify_locked(
    session: AsyncSession, validated: ValidatedDatasetImport
) -> PublicationPrecheck:
    dataset = validated.manifest.dataset
    revision = dataset.source_revision
    publication = await session.scalar(
        sa.select(CanonicalDatasetPublication).where(
            CanonicalDatasetPublication.name == dataset.name,
            CanonicalDatasetPublication.version == dataset.version,
            CanonicalDatasetPublication.source_revision_kind == revision.kind,
            CanonicalDatasetPublication.source_revision_value == revision.value,
        )
    )
    if publication is not None:
        if publication.manifest_digest == validated.manifest_digest:
            return PublicationPrecheck(duplicate=True, components=())
        raise PublicationRefused("identity_conflict")

    for item in validated.tasks:
        org, _, name = item.record.harbor_name.partition("/")
        rows = list(
            await session.scalars(
                sa.select(Task).where(Task.org == org, Task.name == name)
            )
        )
        if any(
            row.digest != item.record.bundle_digest
            or row.archive_digest != item.record.bundle_manifest_digest
            for row in rows
        ):
            raise PublicationRefused("task_identity_conflict", kind="task")

    resolved: list[ResolvedComponent] = []
    for item in sorted(validated.components, key=lambda value: value.record.identity):
        app = item.record
        rows = (
            await session.execute(
                sa.select(RegistryComponent, CatalogApp)
                .join(CatalogApp, CatalogApp.app_id == RegistryComponent.app_id)
                .where(CatalogApp.slug == app.slug, CatalogApp.version == app.version)
            )
        ).all()
        active = [
            component
            for component, catalog_app in rows
            if catalog_app.review_state is SecurityReviewState.APPROVED
            and component.kind is ComponentKind.CATALOG_APP
            and component.review_state is SecurityReviewState.APPROVED
            and component.superseded_by_component_id is None
        ]
        if not rows or not active:
            raise PublicationRefused(
                "unsupported_app_definition", status="unsupported", kind="app"
            )
        matching = [
            component
            for component in active
            if component.digest == app.component.digest
        ]
        if len(matching) != 1:
            raise PublicationRefused("reviewed_component_conflict", kind="app")
        component = matching[0]
        resolved.append(
            ResolvedComponent(
                app_identity=app.identity,
                app_slug=app.slug,
                app_version=app.version,
                component_id=component.component_id,
                component_digest=component.digest,
                layer_manifest_digest=app.component.layer_manifest_digest,
            )
        )
    return PublicationPrecheck(duplicate=False, components=tuple(resolved))


class PostgresDatasetPublisher:
    def __init__(
        self,
        *,
        principal: Principal,
        storage: ObjectStorage,
        session_scope: SessionScope,
    ) -> None:
        self._principal = principal
        self._storage = storage
        self._session_scope = session_scope

    async def precheck(self, validated: ValidatedDatasetImport) -> PublicationPrecheck:
        async with self._session_scope() as session:
            await _lock_publication_identities(session, validated)
            return await _classify_locked(session, validated)
```

The exact branches are: no rows/unapproved/no active approved/only superseded becomes `unsupported_app_definition`; active approved rows with zero or more than one exact digest becomes `reviewed_component_conflict`; exactly one active approved exact digest returns one binding. The precheck context exits before any upload.

- [ ] **Step 4: Run app tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_apps.py -q
```

Expected: known exact approved component passes; all five unsafe states plus ambiguity fail with the stated status/code and zero storage operations.

- [ ] **Step 5: Commit preflight resolution**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/tests/harbor_dataset_test_support.py services/api/tests/test_harbor_dataset_apps.py
git commit -m "feat(api): preflight canonical dataset identities"
```

### Task 5: Upload manifest, task, and component bytes and verify every receipt

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Modify: `services/api/tests/test_harbor_dataset_import.py:append after current line 1421`
- Modify: `services/api/tests/harbor_dataset_test_support.py`

- [ ] **Step 1: Write receipt-order, receipt-mismatch, and storage-failure tests**

```python
async def test_manifest_task_component_upload_receipts_equal_declarations(
    publisher: PostgresDatasetPublisher,
    canonical_app_import: ValidatedDatasetImport,
    recording_storage: RecordingStorage,
) -> None:
    precheck = await publisher.precheck(canonical_app_import)
    uploaded = await publisher.upload(canonical_app_import, precheck.components)

    assert recording_storage.calls == [
        "put_bytes",
        "put_dir_layered",
        "put_dir_layered",
        "put_file",
    ]
    assert (
        uploaded.tasks[0].digest == canonical_app_import.tasks[0].record.bundle_digest
    )
    assert (
        uploaded.tasks[0].archive_digest
        == canonical_app_import.tasks[0].record.bundle_manifest_digest
    )
    assert (
        uploaded.components[0].layer_manifest_digest
        == canonical_app_import.components[0].record.component.layer_manifest_digest
    )
    assert uploaded.objects[0].digest == canonical_app_import.objects[0].record.digest


@pytest.mark.parametrize("receipt_kind", ["manifest", "task", "component", "object"])
async def test_wrong_upload_receipt_refuses_before_relational_write(
    publisher_factory: PublisherFactory,
    canonical_app_import: ValidatedDatasetImport,
    session: AsyncSession,
    receipt_kind: str,
) -> None:
    storage = WrongReceiptStorage(receipt_kind)
    publisher = publisher_factory(storage)
    precheck = await publisher.precheck(canonical_app_import)

    with pytest.raises(PublicationRefused) as caught:
        await publisher.upload(canonical_app_import, precheck.components)

    assert caught.value.code == "publication_conflict"
    assert await canonical_publication_count(session) == 0


async def test_storage_failure_propagates_with_zero_relational_publication(
    publisher_factory: PublisherFactory,
    canonical_app_import: ValidatedDatasetImport,
    session: AsyncSession,
) -> None:
    publisher = publisher_factory(FailingStorage(fail_on_call=2))
    precheck = await publisher.precheck(canonical_app_import)

    with pytest.raises(OSError, match="injected storage failure"):
        await publisher.upload(canonical_app_import, precheck.components)

    assert await canonical_publication_count(session) == 0
```

- [ ] **Step 2: Run upload tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 5
uv run pytest services/api/tests/test_harbor_dataset_import.py -q -k 'upload_receipt or storage_failure'
```

Expected: FAIL with `AttributeError: 'PostgresDatasetPublisher' object has no attribute 'upload'`.

- [ ] **Step 3: Implement typed upload results and exact digest checks**

Extend the bundle import before defining upload records:

```python
from ge_api.services.bundles import (
    PreparedBundle,
    lock_task_identity,
    prepare_bundle,
)
```

Then define:

```python
@dataclass(frozen=True, slots=True)
class UploadedComponent:
    resolved: ResolvedComponent
    layer_manifest_digest: str


@dataclass(frozen=True, slots=True)
class UploadedDataset:
    tasks: tuple[PreparedBundle, ...]
    components: tuple[UploadedComponent, ...]
    objects: tuple[StoredObject, ...]
```

Implement `upload(validated, resolved)` so it:

1. calls `storage.put_bytes(validated.manifest_bytes, content_type="application/vnd.ge.harbor-dataset-manifest.v1+json")` and checks digest and exact byte length;
2. calls `prepare_bundle(storage, snapshot, layered=True)` once per task in manifest ordinal order and checks both Harbor digest and layered manifest receipt;
3. calls `storage.put_dir_layered(snapshot)` once per component in app identity order and checks the returned layered digest;
4. calls streaming `storage.put_file(snapshot, expected_digest=record.digest, content_type=record.content_type)` for each standalone inventory object in manifest digest order and checks exact digest/size;
5. converts only digest/size disagreement into `PublicationRefused("publication_conflict", kind="storage")`; adapter `OSError`, `TimeoutError`, and integrity exceptions propagate after zero relational writes;
6. never calls `get_bytes`, `url_for`, or provider-specific APIs.

```python
def _require_receipt(actual: str, expected: str) -> None:
    if actual != expected:
        raise PublicationRefused("publication_conflict", kind="storage")


async def upload(
    self,
    validated: ValidatedDatasetImport,
    resolved: tuple[ResolvedComponent, ...],
) -> UploadedDataset:
    manifest_receipt = await self._storage.put_bytes(
        validated.manifest_bytes,
        content_type="application/vnd.ge.harbor-dataset-manifest.v1+json",
    )
    _require_receipt(manifest_receipt.digest, validated.manifest_digest)
    if manifest_receipt.size_bytes != len(validated.manifest_bytes):
        raise PublicationRefused("publication_conflict", kind="storage")
    prepared_tasks: list[PreparedBundle] = []
    for item in validated.tasks:
        prepared = await prepare_bundle(self._storage, item.snapshot, layered=True)
        _require_receipt(prepared.digest, item.record.bundle_digest)
        _require_receipt(prepared.archive_digest, item.record.bundle_manifest_digest)
        prepared_tasks.append(prepared)
    resolved_by_identity = {item.app_identity: item for item in resolved}
    uploaded_components: list[UploadedComponent] = []
    for item in sorted(validated.components, key=lambda value: value.record.identity):
        receipt = await self._storage.put_dir_layered(item.snapshot)
        _require_receipt(receipt.digest, item.record.component.layer_manifest_digest)
        uploaded_components.append(
            UploadedComponent(
                resolved=resolved_by_identity[item.record.identity],
                layer_manifest_digest=receipt.digest,
            )
        )
    uploaded_objects: list[StoredObject] = []
    for item in sorted(validated.objects, key=lambda value: value.record.digest):
        receipt = await self._storage.put_file(
            item.snapshot,
            expected_digest=item.record.digest,
            content_type=item.record.content_type,
        )
        _require_receipt(receipt.digest, item.record.digest)
        if receipt.size_bytes != item.record.size_bytes:
            raise PublicationRefused("publication_conflict", kind="storage")
        uploaded_objects.append(receipt)
    return UploadedDataset(
        tuple(prepared_tasks), tuple(uploaded_components), tuple(uploaded_objects)
    )
```

- [ ] **Step 4: Run upload tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_import.py -q -k 'upload_receipt or storage_failure'
```

Expected: all selected tests pass; call order is manifest, ordinal tasks, sorted components.

- [ ] **Step 5: Commit verified uploads**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/tests/harbor_dataset_test_support.py services/api/tests/test_harbor_dataset_import.py
git commit -m "feat(api): upload verified canonical dataset bytes"
```

### Task 6: Publish index, legacy dataset, identity, components, and membership atomically

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Modify: `services/api/tests/test_harbor_dataset_import.py`
- Modify: `services/api/tests/test_harbor_dataset_apps.py`

- [ ] **Step 1: Write the ticket-named successful import and invalid-final-member REDs**

```python
async def test_already_converted_dataset_imports_without_source_adapter(
    canonical_importer: HarborDatasetImporter,
    canonical_root: Path,
    manifest_digest: str,
    session: AsyncSession,
) -> None:
    blocked_modules = {"git", "docker", "temporalio", "httpx"}
    with forbid_imports(blocked_modules):
        report = await canonical_importer.import_harbor_dataset(
            ManifestLocation(canonical_root), manifest_digest
        )

    assert report.status == "accepted"
    projection = await read_canonical_projection(session, report.dataset_identity)
    assert projection.publication.manifest_digest == manifest_digest
    assert [member.ordinal for member in projection.tasks] == list(
        range(report.task_total)
    )
    assert [member.task_digest for member in projection.tasks] == [
        item.bundle_digest for item in projection.manifest.tasks
    ]


async def test_invalid_member_aborts_dataset_publication(
    canonical_two_task_fixture: CanonicalFixture,
    publisher_factory: PublisherFactory,
    session: AsyncSession,
) -> None:
    second = canonical_two_task_fixture.root / "tasks" / "minimal-no-app-2"
    (second / "instruction.md").write_text("changed after manifest validation\n")
    storage = RecordingStorage(valid_storage())
    publisher = publisher_factory(storage)
    importer = HarborDatasetImporter(
        principal=_admin(),
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=ImportLimits(),
    )

    report = await importer.import_harbor_dataset(
        ManifestLocation(canonical_two_task_fixture.root),
        canonical_two_task_fixture.manifest_digest,
    )

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["task_digest_mismatch"]
    assert storage.calls == []
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0


async def test_late_index_failure_rolls_back_all_publication_rows(
    publisher_factory: PublisherFactory,
    canonical_two_task_import: ValidatedDatasetImport,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    real_index = publisher_module.index_prepared_bundle

    async def fail_after_final_index(*args: object, **kwargs: object) -> IngestResult:
        nonlocal calls
        result = await real_index(*args, **kwargs)
        calls += 1
        if calls == 2:
            raise sa.exc.SQLAlchemyError("injected final index failure")
        return result

    monkeypatch.setattr(
        publisher_module, "index_prepared_bundle", fail_after_final_index
    )
    publisher = publisher_factory(valid_storage())

    with pytest.raises(sa.exc.SQLAlchemyError, match="injected final index failure"):
        await publisher.publish(canonical_two_task_import)

    assert calls == 2
    assert await canonical_publication_count(session) == 0
    assert await imported_task_count(session) == 0
```

The two-task fixture must carry two real valid Harbor bundles and two valid layered receipts. The ticket-named test mutates the actual final member after manifest creation and proves M1 refuses before the publisher performs any CAS or DB operation. The separate injected late-index failure occurs after ordinal 1 has flushed and proves transaction rollback rather than preflight refusal.

- [ ] **Step 2: Run publication tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 6
uv run pytest services/api/tests/test_harbor_dataset_import.py -q -k 'already_converted or invalid_member_aborts or late_index_failure'
```

Expected: FAIL with `AttributeError: 'PostgresDatasetPublisher' object has no attribute 'publish'`, because Tasks 4-5 deliberately exposed only precheck and upload phases.

- [ ] **Step 3: Implement the one publication transaction**

Add the transaction-phase imports before `_publish_locked`:

```python
import asyncio

from ge_api.db.tables import (
    CanonicalDatasetComponent,
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
)
from ge_api.services.bundles import IngestResult, index_prepared_bundle
from ge_api.services.ingest import ManifestEntry, dataset_content_hash
from ge_core.models.task import TaskProvenance
```

Add `_publish_locked` and invoke it only after precheck and upload. Build the legacy hash with the existing `dataset_content_hash`/`ManifestEntry`, then insert in this exact order: prepared task index rows, `Dataset`, `CanonicalDatasetPublication`, component bindings, ordered task memberships. The method must flush but not commit; `SessionScope` owns the single commit.

```python
async def _publish_locked(
    self,
    session: AsyncSession,
    validated: ValidatedDatasetImport,
    uploaded: UploadedDataset,
    resolved: tuple[ResolvedComponent, ...],
) -> None:
    manifest = validated.manifest
    results: list[IngestResult] = []
    for prepared in uploaded.tasks:
        results.append(
            await index_prepared_bundle(
                session,
                self._principal,
                prepared,
                provenance=TaskProvenance.BENCHMARK_REFERENCE,
            )
        )
    entries = [
        ManifestEntry(item.record.harbor_name, item.record.bundle_digest)
        for item in validated.tasks
    ]
    dataset = Dataset(
        name=manifest.dataset.name,
        org=manifest.dataset.name.partition("/")[0],
        version=manifest.dataset.version,
        description=manifest.dataset.description,
        content_hash=dataset_content_hash(entries),
        task_count=len(validated.tasks),
        harbor_payload=manifest.dataset.model_dump(mode="json"),
    )
    session.add(dataset)
    await session.flush()
    revision = manifest.dataset.source_revision
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=manifest.dataset.name,
            version=manifest.dataset.version,
            source_revision_kind=revision.kind,
            source_revision_value=revision.value,
            manifest_digest=validated.manifest_digest,
            manifest_format=manifest.format_version,
            converter_name=manifest.converter.name,
            converter_version=manifest.converter.version,
            converter_source_commit=manifest.converter.source_commit,
            converter_mapping_digest=manifest.converter.mapping_digest,
            harbor_version=manifest.harbor.version,
            harbor_source_commit=manifest.harbor.source_commit,
            source_upstream=manifest.provenance.upstream,
            source_digest=manifest.provenance.source_digest,
            license_expression=manifest.provenance.license_expression,
            license_source=manifest.provenance.license_source,
            notices=list(manifest.provenance.notices),
            created_by=self._principal.user_id,
        )
    )
    resolved_by_identity = {item.app_identity: item for item in resolved}
    uploaded_by_identity = {
        item.resolved.app_identity: item for item in uploaded.components
    }
    for item in validated.components:
        component = resolved_by_identity[item.record.identity]
        uploaded_component = uploaded_by_identity[item.record.identity]
        session.add(
            CanonicalDatasetComponent(
                dataset_id=dataset.dataset_id,
                app_identity=item.record.identity,
                app_slug=item.record.slug,
                app_version=item.record.version,
                component_id=component.component_id,
                component_digest=component.component_digest,
                layer_manifest_digest=uploaded_component.layer_manifest_digest,
            )
        )
    for item, result in zip(validated.tasks, results, strict=True):
        record = item.record
        session.add(
            CanonicalDatasetTask(
                dataset_id=dataset.dataset_id,
                ordinal=record.ordinal,
                source_task_id=record.source_task_id,
                harbor_name=record.harbor_name,
                bundle_path=record.bundle_path,
                task_id=result.task.task_id,
                task_digest=record.bundle_digest,
                bundle_manifest_digest=record.bundle_manifest_digest,
                step_count=record.topology.step_count,
                verifier_environment_mode=record.topology.verifier_environment_mode,
                environment_type=record.topology.environment_type,
                criterion_count=record.topology.criterion_count,
                dimensions=list(record.topology.dimensions),
                app_identities=list(record.app_identities),
            )
        )
    await session.flush()
```

The outer publication method must set and reacquire before `_publish_locked`:

```python
async with self._session_scope() as session:
    await session.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
    await _lock_publication_identities(session, validated)
    final = await _classify_locked(session, validated)
    if final.duplicate:
        duplicate = True
    else:
        await self._publish_locked(session, validated, uploaded, final.components)
```

Add `_report` and the first complete success/rollback orchestration below `_publish_locked`:

```python
def _report(
    self,
    validated: ValidatedDatasetImport,
    status: Literal["accepted", "duplicate", "refused", "unsupported"],
    diagnostic: ImportDiagnostic | None = None,
) -> ImportReport:
    dataset = validated.manifest.dataset
    revision = dataset.source_revision
    return ImportReport(
        status=status,
        manifest_digest=validated.manifest_digest,
        format_version=validated.manifest.format_version,
        dataset_identity=(
            dataset.name,
            dataset.version,
            revision.kind,
            revision.value,
        ),
        task_total=len(validated.tasks),
        app_total=len(validated.components),
        diagnostics=() if diagnostic is None else (diagnostic,),
    )


async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
    try:
        initial = await self.precheck(validated)
        uploaded = await self.upload(validated, initial.components)
        duplicate = False
        async with self._session_scope() as session:
            await session.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
            await _lock_publication_identities(session, validated)
            final = await _classify_locked(session, validated)
            if final.duplicate:
                duplicate = True
            else:
                await self._publish_locked(
                    session, validated, uploaded, final.components
                )
        return self._report(validated, "duplicate" if duplicate else "accepted")
    except asyncio.CancelledError:
        raise
    except PublicationRefused as exc:
        return self._report(
            validated,
            exc.status,
            ImportDiagnostic(
                code=exc.code,
                record_kind=exc.kind,
                record_identity=exc.kind,
                detail=f"dataset publication refused: {exc.code}",
            ),
        )
```

Exit the transaction context before returning, so a deferred constraint or commit failure rolls back before its SQLAlchemy exception propagates. This first orchestration intentionally does not short-circuit `initial.duplicate`; Task 7's replay RED proves why that early return is required. It re-raises `asyncio.CancelledError` unchanged.

- [ ] **Step 4: Run success, atomicity, schema, and app tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_apps.py services/api/tests/test_harbor_dataset_constraints.py -q
```

Expected: all selected tests pass; first import inserts one legacy dataset, one publication, exact memberships/components, tasks/gates, and no partial row survives a late failure.

- [ ] **Step 5: Commit atomic publication**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_apps.py
git commit -m "feat(api): publish canonical datasets atomically"
```

### Task 7: Prove replay, conflict, concurrency, failure, and cancellation terminals

**Files:**
- Modify: `services/api/src/ge_api/services/harbor_dataset_publish.py`
- Modify: `services/api/src/ge_api/services/harbor_dataset_import.py:725-865`
- Modify: `services/api/tests/test_harbor_dataset_import.py`
- Create: `services/api/tests/test_z_harbor_dataset_concurrency.py`

- [ ] **Step 1: Write sequential replay and identity-conflict ticket tests**

```python
async def test_identical_manifest_replay_is_a_noop(
    canonical_importer: HarborDatasetImporter,
    canonical_location: ManifestLocation,
    manifest_digest: str,
    session: AsyncSession,
    recording_storage: RecordingStorage,
) -> None:
    first = await canonical_importer.import_harbor_dataset(
        canonical_location, manifest_digest
    )
    before = await snapshot_publication_rows(session, first.dataset_identity)
    calls_before = tuple(recording_storage.calls)

    replay = await canonical_importer.import_harbor_dataset(
        canonical_location, manifest_digest
    )
    after = await snapshot_publication_rows(session, first.dataset_identity)

    assert first.status == "accepted"
    assert replay.status == "duplicate"
    assert after == before
    assert tuple(recording_storage.calls) == calls_before


async def test_identity_reuse_with_different_bytes_is_refused(
    canonical_importer: HarborDatasetImporter,
    conflicting_canonical_location: tuple[ManifestLocation, str],
    accepted_identity: DatasetIdentity,
    session: AsyncSession,
    recording_storage: RecordingStorage,
) -> None:
    before = await snapshot_publication_rows(session, accepted_identity)
    calls_before = tuple(recording_storage.calls)

    report = await canonical_importer.import_harbor_dataset(
        conflicting_canonical_location[0], conflicting_canonical_location[1]
    )

    assert report.status == "refused"
    assert [item.code for item in report.diagnostics] == ["identity_conflict"]
    assert await snapshot_publication_rows(session, accepted_identity) == before
    assert tuple(recording_storage.calls) == calls_before
```

- [ ] **Step 2: Write true Postgres race tests with independent connections**

Use two real `async_sessionmaker` instances against the unique run database and barriers after precheck. Add:

```python
async def test_concurrent_identical_imports_converge_to_accepted_and_duplicate(
    concurrent_publishers: tuple[PostgresDatasetPublisher, PostgresDatasetPublisher],
    canonical_import: ValidatedDatasetImport,
) -> None:
    reports = await asyncio.gather(
        concurrent_publishers[0].publish(canonical_import),
        concurrent_publishers[1].publish(canonical_import),
    )

    assert sorted(report.status for report in reports) == ["accepted", "duplicate"]
    assert await committed_identity_count(canonical_import) == 1
    assert await committed_membership_count(canonical_import) == len(
        canonical_import.tasks
    )


async def test_concurrent_conflicting_imports_converge_to_accept_and_identity_conflict(
    concurrent_publishers: tuple[PostgresDatasetPublisher, PostgresDatasetPublisher],
    conflicting_imports: tuple[ValidatedDatasetImport, ValidatedDatasetImport],
) -> None:
    reports = await asyncio.gather(
        concurrent_publishers[0].publish(conflicting_imports[0]),
        concurrent_publishers[1].publish(conflicting_imports[1]),
    )

    assert sorted(report.status for report in reports) == ["accepted", "refused"]
    refused = next(report for report in reports if report.status == "refused")
    assert [item.code for item in refused.diagnostics] == ["identity_conflict"]
    assert await committed_identity_count(conflicting_imports[0]) == 1
```

Each test uses UUID-suffixed dataset/task identities and leaves its rows in that unique evidence database; it performs no destructive cleanup. Local and CI commands must point this file at a newly named database on every run.

- [ ] **Step 3: Write post-upload DB failure and cancellation tests**

```python
async def test_post_upload_database_failure_leaves_zero_relational_publication(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_publish_locked = PostgresDatasetPublisher._publish_locked

    async def fail_after_membership_flush(
        publisher: PostgresDatasetPublisher,
        session: AsyncSession,
        validated: ValidatedDatasetImport,
        uploaded: UploadedDataset,
        resolved: tuple[ResolvedComponent, ...],
    ) -> None:
        await real_publish_locked(publisher, session, validated, uploaded, resolved)
        raise sa.exc.SQLAlchemyError("injected post-upload database failure")

    monkeypatch.setattr(
        PostgresDatasetPublisher, "_publish_locked", fail_after_membership_flush
    )
    storage = valid_storage()
    publisher = publisher_factory(storage)

    with pytest.raises(
        sa.exc.SQLAlchemyError, match="injected post-upload database failure"
    ):
        await publisher.publish(canonical_import)

    assert await committed_identity_count(canonical_import) == 0
    assert await committed_imported_task_count(canonical_import) == 0
    assert storage.verified_receipts == expected_receipts(canonical_import)


async def test_cancelled_upload_leaves_only_verified_cas_and_no_relational_rows(
    publisher_factory: PublisherFactory,
    canonical_import: ValidatedDatasetImport,
) -> None:
    storage = BlockingVerifiedStorage(block_on_call=2)
    publisher = publisher_factory(storage)
    operation = asyncio.create_task(publisher.publish(canonical_import))
    await storage.blocked.wait()

    operation.cancel()
    storage.release.set()
    with pytest.raises(asyncio.CancelledError):
        await operation

    assert storage.unverified_objects == set()
    assert await committed_identity_count(canonical_import) == 0


async def test_cancelled_publication_rolls_back_before_snapshot_cleanup(
    canonical_importer: HarborDatasetImporter,
    blocking_publisher: BlockingPublicationPublisher,
    snapshot_parent: Path,
) -> None:
    operation = asyncio.create_task(run_canonical_import(canonical_importer))
    await blocking_publisher.after_first_flush.wait()
    operation.cancel()
    blocking_publisher.release.set()

    with pytest.raises(asyncio.CancelledError):
        await operation

    assert await blocking_publisher.committed_rows() == 0
    assert list(snapshot_parent.iterdir()) == []
```

Also add `test_snapshot_cleanup_failure_does_not_report_accepted`: monkeypatch `shutil.rmtree` to raise `OSError("cleanup refused")` after a successful publisher return and assert the `OSError` propagates rather than exposing an accepted report.

- [ ] **Step 4: Run all new tests to verify RED before recovery logic**

Run:

```bash
set -o pipefail
p116_use_unique_db 7
uv run pytest services/api/tests/test_harbor_dataset_import.py services/api/tests/test_z_harbor_dataset_concurrency.py -q -k 'replay or identity_reuse or concurrent or post_upload or cancelled or cleanup_failure'
```

Expected: `test_identical_manifest_replay_is_a_noop` fails because Task 6 calls upload after `precheck` has classified the exact identity as duplicate, increasing the recording storage call count. The remaining selected tests must either pass or expose an additional terminal-state defect; no fixture parse failure qualifies as the required RED.

- [ ] **Step 5: Complete publication orchestration and cancellation-safe transaction handling**

Implement `publish` as the only orchestration path:

```python
async def publish(self, validated: ValidatedDatasetImport) -> ImportReport:
    try:
        initial = await self.precheck(validated)
        if initial.duplicate:
            return self._report(validated, "duplicate")
        uploaded = await self.upload(validated, initial.components)
        duplicate = False
        async with self._session_scope() as session:
            await session.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
            await _lock_publication_identities(session, validated)
            final = await _classify_locked(session, validated)
            if final.duplicate:
                duplicate = True
            else:
                await self._publish_locked(
                    session, validated, uploaded, final.components
                )
        return self._report(validated, "duplicate" if duplicate else "accepted")
    except asyncio.CancelledError:
        raise
    except PublicationRefused as exc:
        return self._report(
            validated,
            exc.status,
            ImportDiagnostic(
                code=exc.code,
                record_kind=exc.kind,
                record_identity=exc.kind,
                detail=f"dataset publication refused: {exc.code}",
            ),
        )
```

`_report` derives identity/task/app counts exclusively from `validated`; it accepts zero or one diagnostic. Do not catch `BaseException`; cancellation and cleanup failure must propagate. Update `session_scope` only if the cancellation test proves SQLAlchemy close does not roll back before return; if needed, change its handler from `except Exception` to `except BaseException`, call `rollback`, and re-raise, then run all session tests.

- [ ] **Step 6: Run replay/race/failure/cancellation tests to verify GREEN**

Run with a newly created, never-reused database name:

```bash
set -o pipefail
export P116_TEST_DB=ge_test_p116_m2_races_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_TEST_DB"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_TEST_DB"
uv run pytest services/api/tests/test_harbor_dataset_import.py services/api/tests/test_z_harbor_dataset_concurrency.py -q
```

Expected: all selected tests pass; race outcomes are exactly accepted/duplicate and accepted/identity-conflict; no command removes the evidence database.

- [ ] **Step 7: Commit terminal behavior**

```bash
git add services/api/src/ge_api/services/harbor_dataset_publish.py services/api/src/ge_api/services/harbor_dataset_import.py services/api/src/ge_api/db/session.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_z_harbor_dataset_concurrency.py
git commit -m "fix(api): converge canonical publication terminals"
```

Omit `db/session.py` from `git add` if the cancellation test passed without changing it.

### Task 8: Wire normal canonical CLI write mode through configured storage and Postgres

**Files:**
- Modify: `services/api/src/ge_api/cli.py:72-78, 181-258, 770-828`
- Modify: `services/api/tests/test_harbor_dataset_import_cli.py:33-166`
- Modify: `services/api/tests/test_startup.py:34-70`

- [ ] **Step 1: Write failing normal-write wiring tests**

```python
async def test_canonical_write_cli_uses_configured_storage_session_and_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reached: dict[str, object] = {}
    storage = object()

    monkeypatch.setattr(cli, "build_object_storage", lambda settings: storage)
    monkeypatch.setattr(cli, "get_settings", lambda: object())
    monkeypatch.setattr(cli, "session_scope", recording_session_scope(reached))
    monkeypatch.setattr(cli, "_ensure_user", recording_admin(reached))
    monkeypatch.setattr(cli, "PostgresDatasetPublisher", recording_publisher(reached))
    monkeypatch.setattr(cli, "HarborDatasetImporter", successful_importer(reached))
    args = cli.build_parser().parse_args(
        [
            "dataset",
            str(DATASET_ROOT),
            "--expected-digest",
            MANIFEST_DIGEST,
            "--as-user",
            "dev-admin",
        ]
    )

    result = await cli._run_dataset(args)

    assert result == 0
    assert reached["storage"] is storage
    assert reached["principal"].role is Role.ADMIN
    assert reached["publisher_session_scope"] is cli.session_scope
    assert reached["dry_run"] is False


async def test_api_and_canonical_cli_share_object_storage_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    constructed: list[object] = []
    storage = RecordingGcsStorage("bucket", project="project")
    monkeypatch.setattr(storage_factory, "GcsStorage", lambda *args, **kwargs: storage)
    configure_gcs_environment(monkeypatch, tmp_path)
    get_settings.cache_clear()
    try:
        app = create_app(ApiSettings())
        async with lifespan(app):
            constructed.append(app.state.services.storage)
        constructed.append(build_object_storage(get_settings()))
    finally:
        get_settings.cache_clear()

    assert constructed == [storage, storage]
```

The second test may record two distinct instances if the factory constructs per process; assert both are `RecordingGcsStorage` built from the same bucket/project/signer tuple. Do not require object identity across process boundaries.

- [ ] **Step 2: Run CLI/startup tests to verify RED**

Run:

```bash
set -o pipefail
p116_use_unique_db 8
uv run pytest services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_startup.py -q -k 'canonical_write or share_object_storage'
```

Expected: canonical write returns exit 2 with `canonical manifest import currently requires --dry-run`, and no `PostgresDatasetPublisher` is constructed.

- [ ] **Step 3: Enable write mode while preserving rejecting dry-run wiring**

Import `DatasetPublisher` from `harbor_dataset_import` and `PostgresDatasetPublisher` from `harbor_dataset_publish`. Replace only the `expected_digest` branch with:

```python
if args.expected_digest is not None:
    identity: IdentityProvider = DevHeaderIdentity()
    authenticated = await identity.principal_for(args.as_user)
    if authenticated is None or authenticated.role is not Role.ADMIN:
        print("canonical manifest import requires an admin identity", file=sys.stderr)
        return 2
    if args.dry_run:
        principal = authenticated
        publisher: DatasetPublisher = RejectingDatasetPublisher()
    else:
        storage = build_object_storage(get_settings())
        async with session_scope() as session:
            principal = await _ensure_user(session, args.as_user)
        if not principal.is_admin:
            print(
                "canonical manifest import requires an admin identity", file=sys.stderr
            )
            return 2
        publisher = PostgresDatasetPublisher(
            principal=principal,
            storage=storage,
            session_scope=session_scope,
        )
    importer = HarborDatasetImporter(
        principal=principal,
        reader=LocalManifestReader(),
        publisher=publisher,
        limits=ImportLimits(),
    )
    canonical_report = await importer.import_harbor_dataset(
        ManifestLocation(root=args.path),
        args.expected_digest,
        dry_run=args.dry_run,
    )
    print(f"{canonical_report.status} {canonical_report.manifest_digest}")
    for diagnostic in canonical_report.diagnostics:
        print(diagnostic.code, diagnostic.record_identity)
    return (
        0
        if canonical_report.status
        in {
            "accepted",
            "duplicate",
            "dry_run_valid",
        }
        else 2
    )
```

Change parser help from `M1 requires --dry-run` to `Dry run validates without Postgres or object-storage writes.` Do not route canonical manifests through legacy `ingest_dataset`, `--limit`, `--commit-every`, digest-drift, image, or converter paths.

- [ ] **Step 4: Run all CLI/startup tests to verify GREEN**

Run:

```bash
set -o pipefail
uv run pytest services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_startup.py -q
```

Expected: all selected tests pass; M1 dry-run still forbids storage/session construction, write mode uses configured storage plus `session_scope`, and API startup selects storage through the same factory.

- [ ] **Step 5: Commit CLI wiring**

```bash
git add services/api/src/ge_api/cli.py services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_startup.py
git commit -m "feat(api): enable canonical dataset CLI publication"
```

### Task 9: Run full local gates, enforce the line cap, and obtain lightweight independent review

**Files:**
- Modify only files already owned by Tasks 1-8 when a check or review identifies a concrete defect.

- [ ] **Step 1: Create a unique full-gate database and run formatting**

```bash
set -o pipefail
export P116_FULL_DB=ge_test_p116_m2_full_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_FULL_DB"
export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_FULL_DB"
uv run ruff format .
```

Expected: formatter exits 0. Keep the database; do not destructively clean it.

- [ ] **Step 2: Run focused migration/import/storage/CLI checks**

```bash
set -o pipefail
uv run pytest services/api/tests/test_migrations.py services/api/tests/test_bundles.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_apps.py services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_startup.py services/api/tests/test_z_harbor_dataset_concurrency.py packages/ge-core/tests/test_object_storage_contract.py packages/ge-core/tests/test_gcs_storage.py -q
```

Expected: all selected tests pass; no skip is accepted for a ticket-named M2 test.

- [ ] **Step 3: Run the complete repository gate**

```bash
set -o pipefail
make check
```

Expected: ruff, formatting, mypy, all non-Docker Python tests, Vitest, and Playwright pass.

- [ ] **Step 4: Measure the production-line budget separately from tests and migration**

```bash
set -o pipefail
git diff --numstat 199f4f99b466c888672e1b220f267f9567616df4 -- services/api/src packages/ge-core/src | awk '$1 ~ /^[0-9]+$/ { added += $1 } END { print "human-authored production additions=" added; if (added > 2000) exit 2; if (added > 1800) exit 1 }'
```

Expected: exit 0 and `human-authored production additions=` at most `1800`. Exit 1 requires reducing the implementation before review; exit 2 is a hard scope failure.

- [ ] **Step 5: Run a lightweight independent Devin review against the real diff**

```bash
set -o pipefail
devin -p --permission-mode auto -- "Review only the git diff from 199f4f99b466c888672e1b220f267f9567616df4 in this repository for ticket 116 M2. Read the approved design at /Users/djb/Projects/docs-obs/General-Environments/proofs/p1/116-harbor-dataset-import.md lines 449-602. Report the exact changed-file count you inspected. Check schema raw constraints, behavior-preserving bundle split, typed aggregate consistency, deterministic lock order, pre-upload component resolution, receipt verification, atomicity, replay/conflict/concurrency, cancellation, CLI/API storage wiring, M2 exclusions, and test causality. Do not edit files. Return blocking findings with file and line, then advisory findings." | tee /tmp/p116-m2-independent-review.txt
```

Expected: reviewer reports a nonzero changed-file count matching `git diff --name-only 199f4f99b466c888672e1b220f267f9567616df4 | wc -l` and either `no blocking findings` or concrete file/line findings. A no-op review or wrong file count is invalid and must be rerun.

- [ ] **Step 6: Fix every valid owned finding with strict RED/GREEN evidence**

For each accepted finding: add or strengthen one focused test, run it to observe the described failure, make the smallest production change, and rerun that test. Before the final gate, run `set -o pipefail; export P116_REVIEW_DB=ge_test_p116_m2_review_$(date +%Y%m%d%H%M%S); createdb -h localhost -U ge "$P116_REVIEW_DB"; export GE_API_TEST_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_REVIEW_DB"; make check` so committed concurrency evidence from the prior database cannot affect migration round-trip coverage. Record a one-line reason beside any rebutted finding in the implementation handoff; do not weaken assertions.

- [ ] **Step 7: Commit review fixes and final local evidence**

```bash
git status --short
git add packages/ge-core/src/ge_core/ports/storage.py packages/ge-core/src/ge_core/adapters/local_storage.py packages/ge-core/src/ge_core/adapters/gcs_storage.py packages/ge-core/tests/test_object_storage_contract.py packages/ge-core/tests/test_gcs_storage.py services/api/migrations/versions/20260825_0100_116_canonical_dataset_publication.py services/api/src/ge_api/db/session.py services/api/src/ge_api/db/tables/__init__.py services/api/src/ge_api/db/tables/canonical_datasets.py services/api/src/ge_api/db/tables/catalog.py services/api/src/ge_api/db/tables/harbor.py services/api/src/ge_api/services/bundles.py services/api/src/ge_api/services/harbor_dataset_import.py services/api/src/ge_api/services/harbor_dataset_publish.py services/api/src/ge_api/cli.py services/api/tests/harbor_dataset_test_support.py services/api/tests/test_bundles.py services/api/tests/test_harbor_dataset_apps.py services/api/tests/test_harbor_dataset_constraints.py services/api/tests/test_harbor_dataset_import.py services/api/tests/test_harbor_dataset_import_cli.py services/api/tests/test_migrations.py services/api/tests/test_startup.py services/api/tests/test_z_harbor_dataset_concurrency.py
git commit -m "test(api): close canonical publication review findings"
```

Expected: commit succeeds. If review produced no code changes, omit this commit rather than creating an empty commit.

### Task 10: Run real GCS, migrated Postgres, normal CLI/API, and materialization acceptance

**Files:**
- No source edits. Use the checked-in/generated small canonical M2 fixture and normal application entry points.

- [ ] **Step 1: Establish non-secret acceptance configuration and a unique evidence database**

```bash
set -o pipefail
export P116_ACCEPT_DB=ge_accept_p116_m2_$(date +%Y%m%d%H%M%S)
createdb -h localhost -U ge "$P116_ACCEPT_DB"
export GE_API_DATABASE_URL="postgresql+asyncpg://ge:ge@localhost:5432/$P116_ACCEPT_DB"
export GE_STORAGE__BACKEND=gcs
export GE_STORAGE__PROJECT=general-envs-poc-20260824
export GE_STORAGE__BUCKET=general-envs-poc-20260824-cas
: "${GE_STORAGE__SIGNING_SERVICE_ACCOUNT:?set the approved POC signing service-account identifier}"
gcloud auth application-default print-access-token >/dev/null
(cd services/api && uv run alembic upgrade head)
(cd services/api && uv run alembic current)
```

Expected: ADC check exits 0 without printing the token; Alembic current prints `116a1b2c3d4e (head)`. Do not put credential values in shell history, logs, manifests, Postgres, or evidence files.

- [ ] **Step 2: Generate the small canonical app fixture and seed only its approved catalog prerequisite**

Run the test-support fixture builder into a fresh path, print only its path and manifest digest, then seed an approved `CatalogApp` and `RegistryComponent` through normal ORM/session wiring using the generated manifest's exact slug/version/tree digest:

```bash
set -o pipefail
export P116_FIXTURE_ROOT=/tmp/p116-m2-fixture-$P116_ACCEPT_DB
uv run python -c 'import sys; from pathlib import Path; sys.path.insert(0, "services/api/tests"); from harbor_dataset_test_support import write_acceptance_fixture; fixture = write_acceptance_fixture(Path("'"$P116_FIXTURE_ROOT"'")); print(fixture.manifest_digest)' > /tmp/p116-m2-manifest-digest.txt
export P116_MANIFEST_DIGEST=$(cat /tmp/p116-m2-manifest-digest.txt)
uv run python - <<'PY'
import asyncio
import json
import os
from pathlib import Path

from ge_api.db.session import session_scope
from ge_api.db.tables import CatalogApp, RegistryComponent, User
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
from ge_core.ports.identity import Role


async def seed() -> None:
    root = Path(os.environ["P116_FIXTURE_ROOT"])
    manifest = json.loads((root / "harbor-dataset-manifest.v1.json").read_bytes())
    app = manifest["apps"][0]
    async with session_scope() as session:
        session.add(User(user_id="dev-admin", role=Role.ADMIN, display_name="Dev Admin"))
        await session.flush()
        catalog = CatalogApp(
            slug=app["slug"],
            name=app["definition"]["name"],
            description=app["definition"]["description"],
            version=app["version"],
            source_repo_url=app["definition"]["source_repo_url"],
            source_commit=app["definition"]["source_commit"],
            license=app["definition"]["license_expression"],
            transport=McpTransport(app["definition"]["transport"]),
            command=app["definition"]["command"],
            args=app["definition"]["args"],
            url=app["definition"]["url"],
            image_ref=app["definition"]["image_ref"],
            install_lines=app["definition"]["install_lines"],
            is_stateful=app["definition"]["is_stateful"],
            seed_data_digest=app["definition"]["seed_data_digest"],
            state_dump_command=app["definition"]["state_dump_command"],
            state_dump_path=app["definition"]["state_dump_path"],
            review_state=SecurityReviewState.APPROVED,
            reviewed_by="dev-admin",
            submitted_by="dev-admin",
        )
        session.add(catalog)
        await session.flush()
        session.add(
            RegistryComponent(
                kind=ComponentKind.CATALOG_APP,
                org="fixture",
                name=app["slug"],
                version=app["version"],
                digest=app["component"]["digest"],
                publisher_id="dev-admin",
                app_id=catalog.app_id,
                description="Ticket 116 real acceptance component",
                license=app["definition"]["license_expression"],
                review_state=SecurityReviewState.APPROVED,
            )
        )


asyncio.run(seed())
PY
```

Expected: fixture digest has `sha256:` plus 64 lowercase hex characters; seed transaction exits 0. This setup does not publish a dataset and does not bypass the normal importer.

- [ ] **Step 3: Run the normal admin CLI write and read back exact relational projections**

```bash
set -o pipefail
uv run ge-ingest dataset "$P116_FIXTURE_ROOT" --expected-digest "$P116_MANIFEST_DIGEST" --as-user dev-admin | tee /tmp/p116-m2-first-import.txt
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "SELECT p.name, p.version, p.source_revision_kind, p.source_revision_value, p.manifest_digest, d.content_hash, d.task_count, t.ordinal, t.task_digest, t.bundle_manifest_digest, c.app_identity, c.component_digest, c.layer_manifest_digest, p.created_at FROM canonical_dataset_publications p JOIN datasets d USING (dataset_id) JOIN canonical_dataset_tasks t USING (dataset_id) JOIN canonical_dataset_components c USING (dataset_id) ORDER BY t.ordinal, c.app_identity" > /tmp/p116-m2-relational-first.txt
```

Expected: CLI prints `accepted $P116_MANIFEST_DIGEST`; query emits one publication, dense ordinal order, exact task/layer digests, exact component/tree layer binding, and a creation timestamp.

- [ ] **Step 4: Materialize the task from native GCS and independently revalidate Harbor identity**

```bash
set -o pipefail
export P116_MATERIALIZED=/tmp/p116-m2-materialized-$P116_ACCEPT_DB
uv run python - <<'PY'
import asyncio
import json
import os
from pathlib import Path

import sqlalchemy as sa

from ge_api.db.session import session_scope
from ge_api.db.tables import CanonicalDatasetPublication, CanonicalDatasetTask
from ge_api.services.bundles import harbor_content_digest, parse_bundle
from ge_core.adapters.factory import build_object_storage
from ge_core.config import get_settings


async def verify() -> None:
    storage = build_object_storage(get_settings())
    manifest_path = (
        Path(os.environ["P116_FIXTURE_ROOT"])
        / "harbor-dataset-manifest.v1.json"
    )
    manifest = json.loads(manifest_path.read_bytes())
    missing = [
        item["digest"]
        for item in manifest["objects"]
        if not await storage.exists(item["digest"])
    ]
    assert missing == []
    async with session_scope() as session:
        row = (
            await session.execute(
                sa.select(CanonicalDatasetTask)
                .join(
                    CanonicalDatasetPublication,
                    CanonicalDatasetPublication.dataset_id
                    == CanonicalDatasetTask.dataset_id,
                )
                .where(
                    CanonicalDatasetPublication.manifest_digest
                    == os.environ["P116_MANIFEST_DIGEST"]
                )
                .order_by(CanonicalDatasetTask.ordinal)
            )
        ).scalars().first()
        assert row is not None
        digest = row.bundle_manifest_digest
        expected_harbor = row.task_digest
    target = Path(os.environ["P116_MATERIALIZED"])
    assert not target.exists()
    await storage.materialise_dir(digest, target)
    metadata = parse_bundle(target)
    assert metadata.schema_valid is True
    assert harbor_content_digest(target) == expected_harbor
    print(metadata.qualified_name, expected_harbor)


asyncio.run(verify())
PY
```

Expected: every V1 inventory digest exists in GCS, then the command prints the fixture Harbor task name and exact declared Harbor digest. The target started nonexistent/empty, bytes came through native `GcsStorage`, and existing parser/digest validation passed with the local fixture source unused.

- [ ] **Step 5: Prove exact replay changes no rows, timestamps, or GCS object identities**

```bash
set -o pipefail
uv run python - <<'PY' > /tmp/p116-m2-gcs-after-first.txt
import asyncio
from ge_core.adapters.factory import build_object_storage
from ge_core.config import get_settings

async def main() -> None:
    storage = build_object_storage(get_settings())
    print("\n".join([digest async for digest in storage.iter_digests()]))

asyncio.run(main())
PY
uv run ge-ingest dataset "$P116_FIXTURE_ROOT" --expected-digest "$P116_MANIFEST_DIGEST" --as-user dev-admin | tee /tmp/p116-m2-replay.txt
psql "${GE_API_DATABASE_URL/+asyncpg/}" -v ON_ERROR_STOP=1 -Atc "SELECT p.name, p.version, p.source_revision_kind, p.source_revision_value, p.manifest_digest, d.content_hash, d.task_count, t.ordinal, t.task_digest, t.bundle_manifest_digest, c.app_identity, c.component_digest, c.layer_manifest_digest, p.created_at FROM canonical_dataset_publications p JOIN datasets d USING (dataset_id) JOIN canonical_dataset_tasks t USING (dataset_id) JOIN canonical_dataset_components c USING (dataset_id) ORDER BY t.ordinal, c.app_identity" > /tmp/p116-m2-relational-replay.txt
uv run python - <<'PY' > /tmp/p116-m2-gcs-after-replay.txt
import asyncio
from ge_core.adapters.factory import build_object_storage
from ge_core.config import get_settings

async def main() -> None:
    storage = build_object_storage(get_settings())
    print("\n".join([digest async for digest in storage.iter_digests()]))

asyncio.run(main())
PY
cmp /tmp/p116-m2-relational-first.txt /tmp/p116-m2-relational-replay.txt
cmp /tmp/p116-m2-gcs-after-first.txt /tmp/p116-m2-gcs-after-replay.txt
```

Expected: replay CLI prints `duplicate $P116_MANIFEST_DIGEST`; both `cmp` commands exit 0, proving unchanged rows/timestamp and no new object identity. Do not remove either database or CAS object.

- [ ] **Step 6: Start the normal API against the same Postgres/GCS configuration and resolve the imported task**

```bash
set -o pipefail
export P116_TASK_ID=$(psql "${GE_API_DATABASE_URL/+asyncpg/}" -Atc "SELECT task_id FROM canonical_dataset_tasks ORDER BY ordinal LIMIT 1")
uv run uvicorn ge_api.main:app --host 127.0.0.1 --port 8116 > /tmp/p116-m2-api.log 2>&1 &
export P116_API_PID=$!
trap 'kill "$P116_API_PID" 2>/dev/null || true' EXIT
for attempt in 1 2 3 4 5 6 7 8 9 10; do
  if curl --fail --silent http://127.0.0.1:8116/health >/dev/null; then break; fi
  sleep 1
done
curl --fail --silent -H 'X-Dev-User: dev-admin' "http://127.0.0.1:8116/tasks/$P116_TASK_ID" > /tmp/p116-m2-api-task.json
uv run python -c 'import json; from pathlib import Path; value=json.loads(Path("/tmp/p116-m2-api-task.json").read_text()); assert value["task_id"] == "'"$P116_TASK_ID"'"; assert value["bundle_url"].startswith("https://"); print(value["task_id"], value["digest"])'
kill "$P116_API_PID"
wait "$P116_API_PID" || true
trap - EXIT
```

Expected: health succeeds, task detail resolves through normal dependencies and same configured `Services.storage`, signed bundle URL is HTTPS, and task id/digest match Postgres.

- [ ] **Step 7: Record final acceptance and scope evidence**

Record command outputs, the unique database name, fixture manifest digest, first/replay statuses, relational projection, materialized Harbor digest, API task response digest, and unchanged GCS identity comparison in the implementation handoff. Record no access token, signed URL, credential value, bucket object body, or sensitive trajectory. State explicitly that private apps, durable reports, the 20-item sample, and all 480 APEX tasks were not run in M2.

## Final self-review checklist for the implementer

- [ ] Every approved-design requirement in lines 449-602 maps to a passing named test or real acceptance step above.
- [ ] Ticket names are present and passing: `test_already_converted_dataset_imports_without_source_adapter`, `test_manifest_binds_every_task_digest`, `test_identical_manifest_replay_is_a_noop`, `test_identity_reuse_with_different_bytes_is_refused`, `test_invalid_member_aborts_dataset_publication`, `test_dry_run_is_read_only`, `test_manifest_format_is_versioned_and_closed`, and `test_known_app_resolves_by_reviewed_component_digest`.
- [ ] The plan introduces `PreparedBundle`, validated aggregate records, resolved/uploaded records, and publisher methods before any later task uses them; names/signatures remain identical in every task.
- [ ] No implementation creates private apps, durable reports, source adapters, converter execution, provider URI columns, or full-corpus machinery.
- [ ] Sequential replay performs zero storage operations; concurrent replay may perform only generation-guarded idempotent CAS operations.
- [ ] Manifest bytes, Harbor task digest, layered storage digest, component tree digest, and legacy suite hash remain distinct typed/column concepts.
- [ ] Raw SQL cannot create malformed canonical identity, sparse membership, wrong exact task digest, or unsafe reviewed-component binding.
- [ ] Failure/cancellation leaves no relational publication, and cleanup failure never reports success.
- [ ] Production additions are at most 1,800 and never exceed 2,000; migration and tests are counted separately.
- [ ] All commands use unique databases and none performs destructive database or GCS cleanup.
